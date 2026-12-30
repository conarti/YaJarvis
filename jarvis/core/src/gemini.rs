use serde_json::{Value, json};
use std::{
    collections::HashMap,
    sync::{LazyLock, Mutex},
    time::{Duration, Instant},
};

/// Модели, у которых поиск Google не пускают на этом тарифе. На бесплатном ключе новые живые
/// модели (3.8 Live, 3.1 Flash Live) с googleSearch сразу отвечают «exceeded your current quota»,
/// а без поиска работают. Тогда разговор открываем без поиска и не считаем ключ исчерпанным.
static SEARCH_BLOCKED: LazyLock<Mutex<HashMap<String, Instant>>> = LazyLock::new(Mutex::default);
const SEARCH_RETRY: Duration = Duration::from_secs(12 * 3600);

pub(crate) fn search_blocked(model: &str) -> bool {
    SEARCH_BLOCKED.lock().unwrap().get(model).is_some_and(|at| at.elapsed() < SEARCH_RETRY)
}

pub(crate) fn block_search(model: &str) {
    SEARCH_BLOCKED.lock().unwrap().insert(model.to_string(), Instant::now());
    log::info!("Gemini: на {model} поиск в интернете недоступен по квоте — отвечаю без него (YouTube, музыка и дом работают)");
}

/// Сколько подсказок языка убрать из setup для модели: 0 — ни одной, 1 — язык голоса, 2 — и язык расшифровки.
/// Список кодов у Gemini Live не описан: незнакомый код закрывает сессию, и тогда разговор открываем без него.
static LANGUAGE_RELAXED: LazyLock<Mutex<HashMap<String, u8>>> = LazyLock::new(Mutex::default);

/// Отказ из-за кода языка (а не ключа, квоты или сети).
pub(crate) fn is_language_error(msg: &str) -> bool {
    let m = msg.to_lowercase();
    !m.contains("api key") && (m.contains("language") || m.contains("invalid argument"))
}

/// Убрать следующую подсказку языка для модели. `false` — убирать больше нечего.
pub(crate) fn relax_language(model: &str, language: &str) -> bool {
    if language_code(language).is_none() {
        return false;
    }
    let mut relaxed = LANGUAGE_RELAXED.lock().unwrap();
    let level = relaxed.entry(format!("{model}/{language}")).or_default();
    // У моделей без каталога голосов язык голоса и так не передаём.
    let next = if *level == 0 && has_voice_catalog(model) { 1 } else { 2 };
    if *level >= next {
        return false;
    }
    *level = next;
    log::warn!(
        "Gemini: {model} не принял код языка «{language}» — открываю разговор без {}",
        if next == 1 { "языка голоса" } else { "подсказки языка" }
    );
    true
}

fn language_code(language: &str) -> Option<&'static str> {
    match language {
        "ru" => Some("ru-RU"),
        "en" => Some("en-US"),
        "uk" => Some("uk-UA"),
        "kk" => Some("kk-KZ"),
        _ => None,
    }
}

/// Отказ по квоте/тарифу (а не сеть или ключ).
pub(crate) fn is_quota_error(msg: &str) -> bool {
    let m = msg.to_lowercase();
    m.contains("exceeded your current quota") || m.contains("resource_exhausted") || m.contains("check your plan")
}

pub(crate) fn valid_effort(level: &str) -> bool {
    matches!(level, "minimal" | "low" | "medium" | "high" | "xhigh")
}

pub(crate) fn apply_effort(body: &mut Value, level: &str, interaction: bool) {
    if interaction {
        body["generation_config"]["thinking_level"] = level.into();
    } else {
        body["generationConfig"]["thinkingConfig"]["thinkingLevel"] = level.to_ascii_uppercase().into();
    }
}

pub(crate) fn rejected_effort(err: &str) -> bool {
    let msg = err.to_ascii_lowercase();
    (msg.contains("400") || msg.contains("invalid_argument"))
        && msg.contains("thinking")
}

/// Имена полей у Interactions и generateContent отличаются. Отдельным агентам
/// (например, Deep Research) параметры генерации текстовых моделей не передаём.
pub(crate) async fn request(
    provider: &crate::plugins::Runtime,
    params: Value,
    level: &str,
    timeout: Duration,
) -> Result<Value, String> {
    let interaction = params["op"] == "interactions.create";
    if valid_effort(level) && (!interaction || params["body"]["model"].is_string()) {
        // Отправляем выбранный уровень без таблицы моделей. Если Google его отклонил,
        // повторяем исходный запрос один раз, сохраняя поиск, историю и инструменты.
        let mut custom = params.clone();
        apply_effort(&mut custom["body"], level, interaction);
        let start = Instant::now();
        match provider.request("gemini", custom, timeout).await {
            Err(err) if rejected_effort(&err) => {
                log::info!("Gemini: уровень {level} недоступен, повторяю с настройками модели");
            }
            result => return result,
        }
        let remaining = timeout.saturating_sub(start.elapsed());
        return provider.request("gemini", params, remaining).await;
    }
    provider.request("gemini", params, timeout).await
}

pub(crate) fn text_body(contents: &[Value], instructions: &str, defs: &[Value], web_search: bool) -> Value {
    let mut body = json!({"contents": contents, "systemInstruction": {"parts": [{"text": instructions}]}});
    let functions = declarations(defs);
    // generateContent требует этот флаг только при совмещении поиска с вызовами функций.
    if web_search && !functions.is_empty() {
        body["toolConfig"] = json!({"includeServerSideToolInvocations": true});
    }
    let mut tools = Vec::new();
    if !functions.is_empty() {
        tools.push(json!({"functionDeclarations": functions}));
    }
    if web_search {
        tools.push(json!({"googleSearch": {}}));
    }
    if !tools.is_empty() {
        body["tools"] = tools.into();
    }
    body
}

/// Убрать googleSearch из списка инструментов запроса, оставив функции (YouTube, дом и т. д.).
pub(crate) fn strip_search(body: &mut Value) -> bool {
    let Some(body) = body.as_object_mut() else { return false };
    let Some(tools) = body.get_mut("tools").and_then(Value::as_array_mut) else { return false };
    let before = tools.len();
    tools.retain(|t| t.get("googleSearch").is_none());
    if tools.len() == before {
        return false;
    }
    if tools.is_empty() {
        body.remove("tools");
    }
    if let Some(config) = body.get_mut("toolConfig").and_then(Value::as_object_mut) {
        config.remove("includeServerSideToolInvocations");
        if config.is_empty() {
            body.remove("toolConfig");
        }
    }
    true
}

pub(crate) fn declarations(tools: &[Value]) -> Vec<Value> {
    tools
        .iter()
        .filter(|tool| tool["type"] == "function")
        .map(|tool| {
            let mut declaration = json!({"name": tool["name"], "description": tool["description"]});
            if let Some(schema) = tool.get("parameters").filter(|schema| schema.is_object()) {
                // Gemini's typed `parameters` field rejects JSON Schema keywords such as
                // additionalProperties. Keep the original schemas in its JSON Schema field.
                declaration["parametersJsonSchema"] = schema.clone();
            }
            declaration
        })
        .collect()
}

/// Модели с большим каталогом голосов (в том числе русскими «ru-ru-…»). Старые живые модели
/// знают только 30 классических голосов, а незнакомое имя молча меняют на свой голос по умолчанию.
pub(crate) fn has_voice_catalog(model: &str) -> bool {
    model == "gemini-live-1" || model.starts_with("gemini-4")
}

/// Голос из расширенного каталога (у классических в имени нет дефиса).
pub(crate) fn is_catalog_voice(voice: &str) -> bool {
    voice.contains('-')
}

const MAX_TOOL_IMAGE_B64: usize = 2 * 1024 * 1024;

fn valid_b64(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= MAX_TOOL_IMAGE_B64
        && s.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'/' | b'='))
}

/* Отделяет base64-снимок от текста, чтобы провайдеры без мультимодальных ответов не получали сырой дамп в контекст */
pub(crate) fn split_tool_media(raw: &str) -> (String, Option<(String, String)>) {
    let trimmed = raw.trim_start();
    if !trimmed.starts_with('{') {
        return (raw.to_owned(), None);
    }
    let Ok(Value::Object(obj)) = serde_json::from_str::<Value>(trimmed) else {
        return (raw.to_owned(), None);
    };
    let Some(text) = obj.get("result").and_then(Value::as_str).filter(|s| !s.is_empty()) else {
        return (raw.to_owned(), None);
    };
    let Some(img) = obj.get("image").and_then(Value::as_object) else {
        return (raw.to_owned(), None);
    };
    let Some(mime) = img
        .get("mime_type")
        .and_then(Value::as_str)
        .filter(|m| matches!(*m, "image/jpeg" | "image/png" | "image/webp"))
    else {
        return (raw.to_owned(), None);
    };
    let Some(data) = img.get("data").and_then(Value::as_str).filter(|d| valid_b64(d)) else {
        return (raw.to_owned(), None);
    };
    (text.to_owned(), Some((mime.to_owned(), data.to_owned())))
}

/// Голос для модели. На старых моделях — запасной голос профиля, а без него голос каталога
/// заменяем похожим классическим.
pub(crate) fn voice_for_model<'a>(model: &str, voice: &'a str, fallback: &'a str) -> &'a str {
    if has_voice_catalog(model) {
        voice
    } else if !fallback.trim().is_empty() && !is_catalog_voice(fallback) {
        fallback.trim()
    } else if !is_catalog_voice(voice) {
        voice
    } else if voice.contains("podcaster") {
        "Sulafat"
    } else {
        "Charon"
    }
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn live_setup(model: &str, voice: &str, fallback_voice: &str, instructions: &str, language: &str, tools: &[Value], web_search: bool, low_sensitivity: bool) -> Value {
    let voice = voice_for_model(model, voice, fallback_voice);
    let mut setup = json!({
        "model": format!("models/{model}"),
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}
        },
        "systemInstruction": {"parts": [{"text": instructions}]},
        "realtimeInputConfig": {
            "automaticActivityDetection": {
                // Короткие ответы («да», «нет», «стоп») иначе не засчитываются как речь.
                "startOfSpeechSensitivity": if low_sensitivity { "START_SENSITIVITY_LOW" } else { "START_SENSITIVITY_HIGH" },
                // Сохраняем начало вопроса, когда VAD слышит голос только после остановки динамика.
                "prefixPaddingMs": 300,
                "endOfSpeechSensitivity": "END_SENSITIVITY_LOW",
                "silenceDurationMs": 750
            }
        },
        "inputAudioTranscription": {},
        "outputAudioTranscription": {}
    });
    let relaxed = LANGUAGE_RELAXED.lock().unwrap().get(&format!("{model}/{language}")).copied().unwrap_or(0);
    if let Some(code) = language_code(language).filter(|_| relaxed < 2) {
        setup["inputAudioTranscription"]["languageCodes"] = json!([code]);
        // У моделей с расширенным каталогом без кода языка может появиться английский акцент.
        if has_voice_catalog(model) && relaxed < 1 {
            setup["generationConfig"]["speechConfig"]["languageCode"] = json!(code);
        }
    }
    let functions = declarations(tools);
    let mut enabled = Vec::new();
    if !functions.is_empty() {
        enabled.push(json!({"functionDeclarations": functions}));
    }
    if web_search {
        enabled.push(json!({"googleSearch": {}}));
    }
    if !enabled.is_empty() {
        setup["tools"] = json!(enabled);
    }
    json!({"setup": setup})
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn thinking_level_uses_each_apis_format_and_preserves_existing_options() {
        for level in ["minimal", "low", "medium", "high", "xhigh"] {
            assert!(valid_effort(level));
            let mut agent = json!({"model":"gemini-test", "tools":[{"type":"google_search"}]});
            apply_effort(&mut agent, level, true);
            assert_eq!(agent["generation_config"]["thinking_level"], level);
            assert_eq!(agent["tools"][0]["type"], "google_search");
            let mut text = json!({"generationConfig":{"temperature":1}});
            apply_effort(&mut text, level, false);
            assert_eq!(text["generationConfig"]["thinkingConfig"]["thinkingLevel"], level.to_ascii_uppercase());
            assert_eq!(text["generationConfig"]["temperature"], 1);
        }
        assert!(!valid_effort(""));
        assert!(!valid_effort("max"));
        assert!(rejected_effort("400 INVALID_ARGUMENT: thinkingLevel is not supported"));
        assert!(!rejected_effort("400 invalid function declaration"));
        assert!(!rejected_effort("429 thinking quota"));
    }

    #[test]
    fn low_sensitivity_only_changes_speech_start_for_live() {
        let config = |low| live_setup("model", "voice", "", "i", "ru", &[], false, low);
        let mut normal = config(false);
        let vad = &mut normal["setup"]["realtimeInputConfig"]["automaticActivityDetection"];
        assert_eq!(vad["startOfSpeechSensitivity"], "START_SENSITIVITY_HIGH");
        vad["startOfSpeechSensitivity"] = "START_SENSITIVITY_LOW".into();
        assert_eq!(normal, config(true));
    }

    #[test]
    fn text_combines_search_and_functions_and_can_retry_without_search() {
        let defs = [json!({"type": "function", "name": "get_time", "description": "Time"})];
        let mut body = text_body(&[], "test", &defs, true);
        assert_eq!(body["tools"][0]["functionDeclarations"][0]["name"], "get_time");
        assert_eq!(body["tools"][1], json!({"googleSearch": {}}));
        assert_eq!(body["toolConfig"]["includeServerSideToolInvocations"], true);

        assert!(strip_search(&mut body));
        assert_eq!(body, text_body(&[], "test", &defs, false));
        assert!(body.get("toolConfig").is_none());
        assert!(!strip_search(&mut body));
    }

    #[test]
    fn text_omits_tool_config_without_functions() {
        let mut body = text_body(&[], "test", &[json!({"type": "web_search"})], true);
        assert_eq!(body["tools"], json!([{"googleSearch": {}}]));
        assert!(body.get("toolConfig").is_none());
        assert!(strip_search(&mut body));
        assert!(body.get("tools").is_none());
        assert_eq!(body, text_body(&[], "test", &[], false));
    }

    #[test]
    fn stripping_search_preserves_function_calling_config() {
        let mut body = text_body(&[], "test", &[json!({"type": "function", "name": "get_time"})], true);
        body["toolConfig"]["functionCallingConfig"] = json!({"mode": "AUTO"});
        assert!(strip_search(&mut body));
        assert_eq!(body["toolConfig"], json!({"functionCallingConfig": {"mode": "AUTO"}}));
    }

    #[test]
    fn live_setup_keeps_nested_json_schema_constraints() {
        let schema = json!({
            "type": "object",
            "additionalProperties": false,
            "properties": {
                "aliases": {"type": "object", "additionalProperties": {"type": "string"}}
            },
            "required": ["aliases"]
        });
        let setup = live_setup(
            "gemini-live-1",
            "Charon",
            "",
            "instructions",
            "ru",
            &[
                json!({"type": "function", "name": "edit_memory", "description": "Edit", "parameters": schema}),
                json!({"type": "web_search"}),
            ],
            true,
            false,
        );
        assert_eq!(setup["setup"]["model"], "models/gemini-live-1");
        assert_eq!(setup["setup"]["generationConfig"]["speechConfig"]["languageCode"], "ru-RU");
        let functions = setup["setup"]["tools"][0]["functionDeclarations"]
            .as_array()
            .unwrap();
        assert_eq!(functions.len(), 1);
        assert_eq!(functions[0]["parametersJsonSchema"], schema);
        assert!(functions[0].get("parameters").is_none());
        assert_eq!(setup["setup"]["tools"][1], json!({"googleSearch": {}}));
        let mut body = json!({"tools": [{"functionDeclarations": []}, {"googleSearch": {}}]});
        assert!(strip_search(&mut body));
        assert_eq!(body["tools"], json!([{"functionDeclarations": []}]));
        assert!(is_quota_error("You exceeded your current quota, please check your plan and billing details"));
        assert!(!is_quota_error("API key not valid"));
        assert_eq!(setup["setup"]["inputAudioTranscription"], json!({"languageCodes": ["ru-RU"]}));
        assert_eq!(setup["setup"]["realtimeInputConfig"]["automaticActivityDetection"]["silenceDurationMs"], 750);
        assert_eq!(setup["setup"]["realtimeInputConfig"]["automaticActivityDetection"]["prefixPaddingMs"], 300);
        assert!(
            live_setup("model", "voice", "", "instructions", "", &[], false, false)["setup"]
                .get("tools")
                .is_none()
        );
        assert_eq!(
            live_setup("model", "voice", "", "instructions", "", &[], false, false)["setup"]["inputAudioTranscription"],
            json!({}),
        );
    }

    #[test]
    fn kazakh_hints_are_sent_and_dropped_one_by_one() {
        let setup = |model: &str| live_setup(model, "Charon", "", "i", "kk", &[], false, false)["setup"].clone();
        let voice_code = |s: &Value| s["generationConfig"]["speechConfig"].get("languageCode").cloned();
        let model = "gemini-4-test-kk";
        let first = setup(model);
        assert_eq!(first["inputAudioTranscription"], json!({"languageCodes": ["kk-KZ"]}));
        assert_eq!(voice_code(&first), Some(json!("kk-KZ")));
        assert!(relax_language(model, "kk"));
        let second = setup(model);
        assert_eq!(second["inputAudioTranscription"], json!({"languageCodes": ["kk-KZ"]}));
        assert_eq!(voice_code(&second), None);
        assert!(relax_language(model, "kk"));
        let third = setup(model);
        assert_eq!(third["inputAudioTranscription"], json!({}));
        assert_eq!(voice_code(&third), None);
        assert!(!relax_language(model, "kk"), "a third refusal is a real error");
        // Без каталога голосов убирать нужно только язык расшифровки.
        assert!(relax_language("gemini-3.8-test-kk", "kk"));
        assert!(!relax_language("gemini-3.8-test-kk", "kk"));
        assert!(!relax_language(model, ""));
        // Другие языки не затронуты.
        assert_eq!(live_setup(model, "Charon", "", "i", "ru", &[], false, false)["setup"]["inputAudioTranscription"], json!({"languageCodes": ["ru-RU"]}));
        assert!(is_language_error("gemini: Unsupported language code 'kk-KZ' for model"));
        assert!(is_language_error("gemini: Request contains an invalid argument."));
        assert!(!is_language_error("API key not valid. Please pass a valid API key."));
        assert!(!is_language_error("You exceeded your current quota"));
    }

    #[test]
    fn russian_catalog_voices_on_live_1_and_gemini_4() {
        for model in ["gemini-live-1", "gemini-4-live"] {
            let config = live_setup(model, "ru-ru-concierge-1", "Kore", "i", "ru", &[], false, false);
            let speech = &config["setup"]["generationConfig"]["speechConfig"];
            assert_eq!(speech["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"], "ru-ru-concierge-1");
            assert_eq!(speech["languageCode"], "ru-RU");
            assert_eq!(voice_for_model(model, "Charon", "Puck"), "Charon");
        }
        let old = live_setup("gemini-3.8-live", "ru-ru-concierge-1", "", "i", "ru", &[], false, false);
        let speech = &old["setup"]["generationConfig"]["speechConfig"];
        assert_eq!(speech["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"], "Charon");
        assert!(speech.get("languageCode").is_none());
        assert_eq!(voice_for_model("gemini-3.1-flash-live-preview", "ru-ru-podcaster-1", ""), "Sulafat");
        assert_eq!(voice_for_model("gemini-3.8-live", "Kore", ""), "Kore");
        assert_eq!(voice_for_model("gemini-3.8-live", "ru-ru-podcaster-1", "Puck"), "Puck");
        assert_eq!(voice_for_model("gemini-3.8-live", "Kore", "Puck"), "Puck");
    }

    #[test]
    fn split_tool_media_extracts_valid_image_and_preserves_plain_text() {
        let plain = "Компьютер подключён";
        assert_eq!(split_tool_media(plain), (plain.to_owned(), None));

        let payload = json!({
            "result": "Окно: Steam",
            "image": {
                "mime_type": "image/jpeg",
                "data": "/9j/4AAQSkZJRg=="
            }
        })
        .to_string();
        assert_eq!(
            split_tool_media(&payload),
            ("Окно: Steam".into(), Some(("image/jpeg".into(), "/9j/4AAQSkZJRg==".into())))
        );

        let bad_mime = json!({
            "result": "Окно",
            "image": { "mime_type": "text/html", "data": "AAAA" }
        })
        .to_string();
        assert_eq!(split_tool_media(&bad_mime), (bad_mime, None));
    }
}
