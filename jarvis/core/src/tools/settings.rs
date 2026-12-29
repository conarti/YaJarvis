//! Explicit projection of everyday settings. Credentials and connection configuration never enter the response.
use serde_json::{Value, json};

pub(crate) const KEYS: &[&str] = &[
    "bt_mix_enabled",
    "bt_volume_linked",
    "bt_volume",
    "music_volume",
    "voice_volume",
    "wake_enabled",
    "wake_interrupt",
    "voice_barge_in",
    "mic_gain_db",
    "mic_boost_db",
    "wake_sensitivity",
    "smart_volume",
    "alice_duck",
    "music_eq",
    "room_eq",
    "led.enabled",
    "led.brightness",
    "led.bt_music",
    "led.bt_display",
    "modes.clock",
    "modes.brightness",
    "night.enabled",
];

pub(crate) fn snapshot(store: &crate::settings::Store) -> Value {
    let s = store.get();
    let mut out = json!({
        "bt_mix_enabled": if crate::multiroom::follower_active() { Value::Null } else { json!(crate::multiroom::mix_enabled(store)) },
        "bt_volume_linked": s.bt_volume_linked, "bt_volume": s.bt_volume,
        "music_volume": s.music_volume, "voice_volume": s.active_profile().volume,
        "wake_enabled": s.wake_enabled, "wake_interrupt": s.wake_interrupt,
        "voice_barge_in": s.voice_barge_in, "mic_gain_db": s.mic_gain_db,
        "mic_boost_db": s.mic_boost_db, "wake_sensitivity": s.wake_sensitivity,
        "smart_volume": s.smart_volume, "alice_duck": s.alice_duck,
        "music_eq": s.music_eq, "room_eq": s.room_eq,
        "led.enabled": s.led.enabled, "led.brightness": s.led.brightness,
        "led.bt_music": s.led.bt_music, "led.bt_display": s.led.bt_display,
        "modes.clock": s.modes.clock, "modes.brightness": s.modes.brightness,
        "night.enabled": s.night.enabled,
    });
    out["mix_scope"] = if crate::multiroom::follower_active() {
        "leader"
    } else if crate::multiroom::mix_scope() == "pair" {
        "pair"
    } else {
        "speaker"
    }
    .into();
    out
}

pub(crate) fn patch(key: &str, value: &Value) -> Result<Value, String> {
    if !KEYS.contains(&key) {
        return Err("Эта настройка доступна только в панели администратора.".into());
    }
    if value.is_null() || value.is_object() {
        return Err("Нужно значение настройки, без вложенных полей.".into());
    }
    Ok(match key.split_once('.') {
        Some((parent, child)) => json!({ parent: { child: value } }),
        None => json!({key: value}),
    })
}

/// Restrict local parsing to an explicit setting request, never interpret a reminder body.
pub(crate) fn local(text: &str, store: &crate::settings::Store) -> Option<Value> {
    let text = crate::fastcmd::norm_text(text);
    let (enable, tail) = if let Some(tail) = text.strip_prefix("включи ") {
        (true, tail)
    } else if let Some(tail) = text
        .strip_prefix("выключи ")
        .or_else(|| text.strip_prefix("отключи "))
    {
        (false, tail)
    } else {
        let source = if text.contains("bluetooth")
            || text.contains("блютуз")
            || text.contains("с компьютера")
        {
            "bt_volume"
        } else if text.contains("музыку") || text.contains("громкость музыки")
        {
            "music_volume"
        } else {
            return None;
        };
        let current = store.with(|s| {
            if source == "bt_volume" {
                s.bt_volume
            } else {
                s.music_volume
            }
        });
        let value = if text.starts_with("сделай ")
            || text.starts_with("прибавь ")
            || text.starts_with("убавь ")
            || text.starts_with("музыку ")
            || text.starts_with("bluetooth ")
        {
            if text.contains("потише") || text.starts_with("убавь ") {
                current - 5
            } else if text.contains("погромче") || text.starts_with("прибавь ") {
                current + 5
            } else {
                return None;
            }
        } else {
            return None;
        };
        return Some(json!({source:value.clamp(0,100)}));
    };
    let key = match tail {
        "смешивание" | "смешивание музыки и bluetooth" | "смешивание музыки и блютуз" => {
            "bt_mix_enabled"
        }
        "привязку громкости bluetooth" | "связь громкости bluetooth" => {
            "bt_volume_linked"
        }
        _ => return None,
    };
    Some(json!({key: enable}))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn settings_projection_rejects_credentials_and_nested_injection() {
        for key in [
            "password_hash",
            "vpn",
            "update_repo",
            "profiles",
            "memory",
            "led",
        ] {
            assert!(patch(key, &json!(true)).is_err());
        }
        assert!(patch("led.enabled", &json!({"token":"secret"})).is_err());
        assert_eq!(
            patch("led.enabled", &json!(false)).unwrap(),
            json!({"led":{"enabled":false}})
        );
        assert_eq!(
            patch("bt_volume", &json!(0)).unwrap(),
            json!({"bt_volume":0})
        );
    }
    #[test]
    fn snapshot_contains_only_approved_keys() {
        let dir =
            std::env::temp_dir().join(format!("jarvis-settings-{}", crate::settings::rand_hex(8)));
        std::fs::create_dir_all(&dir).unwrap();
        let store = crate::settings::Store::open(dir.join("settings.json")).unwrap();
        let view = snapshot(&store);
        assert!(
            view.as_object()
                .unwrap()
                .keys()
                .all(|k| k == "mix_scope" || KEYS.contains(&k.as_str()))
        );
        assert!(local("напомни завтра включи смешивание", &store).is_none());
        assert_eq!(
            local("музыку потише", &store).unwrap(),
            json!({"music_volume":45})
        );
        std::fs::remove_dir_all(dir).unwrap();
    }
}
