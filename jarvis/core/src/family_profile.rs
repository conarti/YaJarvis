//! Construct clean family settings without reading or writing any files.
//! The caller owns separate histories, plugin data, backups, native Alice and device identity.

#[cfg(test)]
mod tests {
    use super::family_profile;
    use crate::settings::{Profile, Settings};
    use serde_json::json;

    fn personal_settings() -> Settings {
        serde_json::from_value(json!({
            "active":"old-profile", "language":"en", "bt_mix_enabled":true,
            "volume":27, "bt_volume":31, "music_volume":33, "mic_gain_db":2,
            "timezone":"Europe/Moscow", "limits":{"max_tool_steps":7},
            "profiles":[{
                "id":"old-profile", "name":"DO_NOT_COPY", "mode":"classic", "engine":"classic",
                "stt_engine":"gemini", "stt_model":"gemini-test-stt", "llm_engine":"openai",
                "llm_model":"test-llm", "tts_engine":"elevenlabs", "tts_voice":"test-voice",
                "tts_model":"test-tts", "voice":"test-live-voice", "volume":29,
                "prompt":"DO_NOT_COPY", "city":"DO_NOT_COPY", "timezone":"DO_NOT_COPY",
                "chatgpt_dot_id":"DO_NOT_COPY", "gemini_agent_id":"DO_NOT_COPY",
                "fallback":"DO_NOT_COPY", "wake_words":["jarvis","profile:DO_NOT_COPY"],
                "legacy_private":"DO_NOT_COPY"
            },{"id":"other", "prompt":"DO_NOT_COPY"}],
            "openai_key":"selected-openai", "gemini_key":"selected-gemini",
            "gemini_keys":["selected-gemini","DO_NOT_COPY"],
            "grok_key":"selected-grok", "elevenlabs_key":"selected-eleven",
            "eleven_keys":[{"key":"selected-eleven","until":42,"why":"DO_NOT_COPY"},{"key":"DO_NOT_COPY"}],
            "chatgpt":{"account":"current-account","refresh":"current-refresh","access":"current-access",
                "expires":123,"plan":"plus","email":"DO_NOT_COPY","history":"DO_NOT_COPY",
                "_local_id":"DO_NOT_COPY","_revision":"DO_NOT_COPY"},
            "chatgpt_active":"DO_NOT_COPY", "chatgpt_auto_switch":true,
            "chatgpt_accounts":[{"id":"DO_NOT_COPY","auth":{"account":"other-account","refresh":"DO_NOT_COPY"},
                "live":{"sessions":19},"status":"DO_NOT_COPY","retry_after":123,
                "services":{"voice":{"status":"DO_NOT_COPY","retry_after":999}}}],
            "home_assistant":{"token":"DO_NOT_COPY"},"ha_bridge_token":"DO_NOT_COPY",
            "yandex_token":"DO_NOT_COPY", "xiaomi":{"token":"DO_NOT_COPY"},"tuya":{"token":"DO_NOT_COPY"},
            "ha_sound_target":"DO_NOT_COPY","double_tap_scene":"DO_NOT_COPY",
            "alarm_stream_url":"DO_NOT_COPY", "speaker_room":"DO_NOT_COPY",
            "password_hash":"DO_NOT_COPY", "session_key":"DO_NOT_COPY", "local_domain":"DO_NOT_COPY",
            "bt_name":"DO_NOT_COPY", "bt_active_mac":"DO_NOT_COPY",
            "bt_devices":[{"mac":"DO_NOT_COPY","name":"DO_NOT_COPY"}],
            "prompts":[{"id":"DO_NOT_COPY","text":"DO_NOT_COPY"}],
            "live_voices":[{"id":"DO_NOT_COPY","prompt":"DO_NOT_COPY"}],
            "legacy_private":"DO_NOT_COPY", "update_repo":"DO_NOT_COPY", "city":"DO_NOT_COPY"
        })).unwrap()
    }

    #[test]
    fn strips_personal_settings_and_keeps_active_models_audio_and_one_key_per_service() {
        let old = personal_settings();
        let before = serde_json::to_value(&old).unwrap();
        let clean = family_profile(&old);
        assert_eq!(
            serde_json::to_value(&old).unwrap(),
            before,
            "input remains unchanged"
        );
        assert!(
            !serde_json::to_string(&clean)
                .unwrap()
                .contains("DO_NOT_COPY")
        );
        assert_eq!(clean.profiles.len(), 1);
        let p = &clean.profiles[0];
        assert_eq!(clean.active, p.id);
        assert_eq!(
            (&p.mode[..], &p.engine[..], &p.llm_model[..]),
            ("classic", "classic", "test-llm")
        );
        assert_eq!(
            (&p.stt_model[..], &p.tts_voice[..], &p.tts_model[..]),
            ("gemini-test-stt", "test-voice", "test-tts")
        );
        assert_eq!(p.volume, 29);
        assert_eq!(p.wake_words, ["jarvis"]);
        assert!(p.prompt.is_empty() && p.extra.is_empty() && clean.prompts.is_empty());
        assert!(clean.home_assistant.as_object().unwrap().is_empty());
        assert!(clean.bt_devices.is_empty() && clean.bt_active_mac.is_empty());
        assert_eq!(
            (
                clean.bt_mix_enabled,
                clean.bt_volume,
                clean.music_volume,
                clean.volume
            ),
            (true, 31, 33, 27)
        );
        assert_eq!(
            (&clean.language[..], &clean.timezone[..], clean.mic_gain_db),
            ("en", "Europe/Moscow", 2)
        );
        assert_eq!(clean.gemini_keys, ["selected-gemini"]);
        assert_eq!(clean.openai_key, "selected-openai");
        assert_eq!(clean.grok_key, "selected-grok");
        assert_eq!(clean.eleven_keys.len(), 1);
        assert_eq!(clean.eleven_keys[0].key, "selected-eleven");
        assert_eq!(clean.eleven_keys[0].until, 0);
    }

    #[test]
    fn keeps_current_chatgpt_auth_instead_of_stale_or_other_accounts() {
        let clean = family_profile(&personal_settings());
        assert_eq!(clean.chatgpt["account"], "current-account");
        assert_eq!(clean.chatgpt["refresh"], "current-refresh");
        assert_eq!(clean.chatgpt["access"], "current-access");
        assert_eq!(clean.chatgpt["expires"], 123);
        assert_eq!(clean.chatgpt["plan"], "plus");
        assert_eq!(clean.chatgpt_accounts.len(), 1);
        assert_eq!(clean.chatgpt_accounts[0].auth, clean.chatgpt);
        assert_eq!(clean.chatgpt_accounts[0].id, clean.chatgpt_active);
        assert_eq!(clean.chatgpt["_local_id"], clean.chatgpt_active);
        assert!(clean.chatgpt.get("email").is_none());
        assert!(clean.chatgpt_accounts[0].services.is_empty());
        assert!(!clean.chatgpt_auto_switch);
        assert_eq!(
            serde_json::to_value(&clean.chatgpt_accounts[0].live).unwrap()["sessions"],
            0
        );
        assert!(clean.chatgpt_accounts[0].status.is_empty());
        assert_eq!(clean.chatgpt_accounts[0].retry_after, 0);
    }

    #[test]
    fn never_selects_another_chatgpt_account_when_current_auth_is_missing() {
        let mut old = personal_settings();
        old.chatgpt = json!({});
        old.chatgpt_active = "missing".into();
        let clean = family_profile(&old);
        assert!(clean.chatgpt_accounts.is_empty() && clean.chatgpt_active.is_empty());
        old.chatgpt_active = "DO_NOT_COPY".into();
        let clean = family_profile(&old);
        assert_eq!(clean.chatgpt["account"], "other-account");
        assert_eq!(clean.chatgpt_accounts.len(), 1);
    }

    #[test]
    fn keeps_vpn_payloads_fingerprint_and_failover_without_personal_labels_or_pc_routes() {
        let mut old = personal_settings();
        old.vless = "synthetic-active-vpn-config".into();
        old.proxy_yandex = true;
        old.vpn_auto_switch = true;
        old.vpn.insert("openai".into(), true);
        old.vpn.insert("plugin:telegram".into(), true);
        old.vpn.insert("plugin:pc-control".into(), true);
        old.vpn.insert("DO_NOT_COPY".into(), true);
        old.vpn_subscriptions = serde_json::from_value(json!([{
            "id":"DO_NOT_COPY","name":"DO_NOT_COPY","url":"https://vpn.example.invalid/subscription",
            "error":"DO_NOT_COPY","send_hwid":true,"fingerprint":"chrome",
            "nodes":[{"id":"DO_NOT_COPY","name":"DO_NOT_COPY","link":"synthetic-active-vpn-config",
                      "host":"vpn.example.invalid","port":443,"network":"tcp","security":"tls",
                      "sni":"vpn.example.invalid","supported":true,"error":"DO_NOT_COPY"}]
        }])).unwrap();
        let clean = family_profile(&old);
        assert_eq!(clean.vless, old.vless);
        assert!(clean.vpn_auto_switch && clean.proxy_yandex);
        assert_eq!(clean.vpn.len(), 2);
        assert_eq!(clean.vpn["openai"], true);
        assert_eq!(clean.vpn["plugin:telegram"], true);
        let sub = &clean.vpn_subscriptions[0];
        assert_eq!(sub.url, old.vpn_subscriptions[0].url);
        assert_eq!(sub.fingerprint, old.vpn_subscriptions[0].fingerprint);
        assert!(sub.send_hwid);
        assert_eq!(sub.nodes[0].link, old.vless);
        assert_eq!(sub.nodes[0].host, "vpn.example.invalid");
        assert!(
            !serde_json::to_string(&clean)
                .unwrap()
                .contains("DO_NOT_COPY")
        );
        assert_ne!(clean.session_key, old.session_key);
    }

    #[test]
    fn empty_profiles_use_safe_defaults_and_pool_only_credentials_keep_one_entry() {
        let mut old = Settings::default();
        old.profiles.clear();
        old.gemini_keys = vec!["pool-key".into(), "unused-key".into()];
        old.eleven_keys = vec![crate::settings::ElevenKey {
            key: "pool-eleven".into(),
            ..Default::default()
        }];
        let clean = family_profile(&old);
        assert_eq!(clean.profiles.len(), 1);
        assert!(clean.profiles[0].prompt.is_empty());
        assert_eq!(clean.gemini_key, "pool-key");
        assert_eq!(clean.elevenlabs_key, "pool-eleven");
        assert!(clean.password_hash.is_empty());
        assert_eq!(clean.profiles[0].engine, Profile::default().engine);
    }
}

/// Preserve explicitly approved AI/VPN credentials, never the surrounding personal state.
/// This does not erase any files. Run it before starting the new environment's services.
/// Panel credentials, device identity, household and Yandex sign-ins belong to the caller.
pub(crate) fn family_profile(old: &crate::settings::Settings) -> crate::settings::Settings {
    use crate::settings::{ElevenKey, Settings, VpnSubNode, VpnSubscription};

    let mut clean = Settings::default();
    clean.extra.clear();
    clean.prompts.clear();
    let mut profile = clean.profiles.remove(0);
    profile.prompt.clear();
    if let Some(p) = old.active_profile_ref() {
        profile.color = p.color;
        profile.mode = p.mode.clone();
        profile.engine = p.engine.clone();
        profile.gemini_effort = p.gemini_effort.clone();
        profile.gemini_low_sensitivity = p.gemini_low_sensitivity;
        profile.live_model = p.live_model.clone();
        profile.gemini_models = p.gemini_models.clone();
        profile.voice = p.voice.clone();
        profile.voice_fallback = p.voice_fallback.clone();
        profile.backend_model = p.backend_model.clone();
        profile.effort = p.effort.clone();
        profile.priority = p.priority;
        profile.web_search = p.web_search;
        profile.idle_s = p.idle_s;
        profile.single_reply = p.single_reply;
        profile.stt_silence_s = p.stt_silence_s;
        profile.llm_model = p.llm_model.clone();
        profile.llm_engine = p.llm_engine.clone();
        profile.llm_plugin = p.llm_plugin.clone();
        profile.tts_voice = p.tts_voice.clone();
        profile.tts_model = p.tts_model.clone();
        profile.tts_engine = p.tts_engine.clone();
        profile.stt_engine = p.stt_engine.clone();
        profile.stt_model = p.stt_model.clone();
        profile.volume = p.volume;
        profile.eleven_volume_boost = p.eleven_volume_boost;
        profile.led = p.led.clone();
        profile.wake_words = p
            .wake_words
            .iter()
            .filter(|word| matches!(word.as_str(), "jarvis" | "alice" | "yandex"))
            .cloned()
            .collect();
        if !p.wake_words.is_empty() && profile.wake_words.is_empty() {
            profile.wake_words.push("jarvis".into());
        }
    }
    clean.active = profile.id.clone();
    clean.profiles = vec![profile];

    clean.openai_key = old.openai_key.clone();
    clean.grok_key = old.grok_key.clone();
    clean.gemini_key = if old.gemini_key.is_empty() {
        old.gemini_keys
            .iter()
            .find(|key| !key.is_empty())
            .cloned()
            .unwrap_or_default()
    } else {
        old.gemini_key.clone()
    };
    if !clean.gemini_key.is_empty() {
        clean.gemini_keys.push(clean.gemini_key.clone());
    }
    clean.elevenlabs_key = if old.elevenlabs_key.is_empty() {
        old.eleven_keys
            .iter()
            .find(|key| !key.key.is_empty())
            .map(|key| key.key.clone())
            .unwrap_or_default()
    } else {
        old.elevenlabs_key.clone()
    };
    if !clean.elevenlabs_key.is_empty() {
        clean.eleven_keys.push(ElevenKey {
            key: clean.elevenlabs_key.clone(),
            ..Default::default()
        });
    }

    // Current tokens may be fresher than the account-list copy. Never fall back to another user.
    let auth = if crate::chatgpt::signed_in(&old.chatgpt) {
        Some(&old.chatgpt)
    } else {
        old.chatgpt_accounts
            .iter()
            .find(|account| account.id == old.chatgpt_active)
            .map(|account| &account.auth)
            .filter(|auth| crate::chatgpt::signed_in(auth))
    };
    if let Some(auth) = auth {
        let mut kept = serde_json::Map::new();
        for field in ["account", "refresh", "access", "plan"] {
            if let Some(value) = auth.get(field).and_then(serde_json::Value::as_str) {
                kept.insert(field.into(), value.into());
            }
        }
        if let Some(expires) = auth.get("expires").and_then(serde_json::Value::as_i64) {
            kept.insert("expires".into(), expires.into());
        }
        clean.chatgpt_active = "family-chatgpt".into();
        kept.insert("_local_id".into(), clean.chatgpt_active.clone().into());
        kept.insert("_revision".into(), "family-profile-v1".into());
        clean.chatgpt = kept.into();
        clean
            .chatgpt_accounts
            .push(crate::chatgpt_accounts::Account {
                id: clean.chatgpt_active.clone(),
                auth: clean.chatgpt.clone(),
                live: Default::default(),
                status: String::new(),
                retry_after: 0,
                services: Default::default(),
            });
    }

    clean.vless = old.vless.clone();
    clean.proxy_yandex = old.proxy_yandex;
    clean.vpn_auto_switch = old.vpn_auto_switch;
    clean.vpn = old
        .vpn
        .iter()
        .filter(|(key, _)| {
            matches!(
                key.as_str(),
                "chatgpt"
                    | "openai"
                    | "gemini"
                    | "grok"
                    | "elevenlabs"
                    | "youtube"
                    | "plugins"
                    | "yandex"
            ) || key.strip_prefix("plugin:").is_some_and(|id| {
                matches!(
                    id,
                    "vpn"
                        | "telegram"
                        | "xiaomi"
                        | "youtube"
                        | "maps-commands"
                        | "training"
                        | "weather"
                        | "probki"
                        | "yandex-maps"
                        | "yandex-music"
                )
            })
        })
        .map(|(key, value)| (key.clone(), *value))
        .collect();
    clean.vpn_subscriptions = old
        .vpn_subscriptions
        .iter()
        .enumerate()
        .map(|(i, sub)| VpnSubscription {
            id: format!("family-sub-{}", i + 1),
            name: format!("VPN {}", i + 1),
            url: sub.url.clone(),
            send_hwid: sub.send_hwid,
            fingerprint: sub.fingerprint,
            nodes: sub
                .nodes
                .iter()
                .enumerate()
                .map(|(n, node)| VpnSubNode {
                    id: format!("family-node-{}-{}", i + 1, n + 1),
                    name: format!("Узел {}", n + 1),
                    link: node.link.clone(),
                    host: node.host.clone(),
                    port: node.port,
                    network: node.network.clone(),
                    security: node.security.clone(),
                    sni: node.sni.clone(),
                    supported: node.supported,
                    ..Default::default()
                })
                .collect(),
            ..Default::default()
        })
        .collect();

    clean.language = old.language.clone();
    clean.timezone = old.timezone.clone();
    clean.wake_enabled = old.wake_enabled;
    clean.wake_interrupt = old.wake_interrupt;
    clean.voice_barge_in = old.voice_barge_in;
    clean.end_chime = old.end_chime;
    clean.wake_reply_enabled = old.wake_reply_enabled;
    clean.wake_reply_instant = old.wake_reply_instant;
    clean.wake_reply_sound = old.wake_reply_sound.clone();
    clean.voice_error_alice = old.voice_error_alice;
    clean.wake_check = old.wake_check;
    clean.wake_sensitivity = old.wake_sensitivity;
    clean.wake_sensitivity_music = old.wake_sensitivity_music;
    clean.wake_sensitivity_reply = old.wake_sensitivity_reply;
    clean.mic_boost_db = old.mic_boost_db;
    clean.mic_gain_db = old.mic_gain_db;
    clean.smart_volume = old.smart_volume;
    clean.smart_speaker_volume = old.smart_speaker_volume;
    clean.music_eq = old.music_eq;
    clean.room_eq = old.room_eq;
    clean.follow_up_s = old.follow_up_s;
    clean.memory.separate = old.memory.separate;
    clean.memory.off = old.memory.off;
    clean.memory.provider = old.memory.provider.clone();
    clean.memory.model = old.memory.model.clone();
    clean.volume = old.volume;
    clean.music_volume = old.music_volume;
    clean.bt_volume = old.bt_volume;
    clean.bt_mix_enabled = old.bt_mix_enabled;
    clean.bt_volume_linked = old.bt_volume_linked;
    clean.alice_duck = old.alice_duck;
    clean.alice_duck_db = old.alice_duck_db;
    clean.vol_scale = old.vol_scale;
    clean.standalone_no_alice = old.standalone_no_alice;
    clean.bt_mode = old.bt_mode.clone();
    clean.bt_codec_quality = old.bt_codec_quality.clone();
    clean.bt_auto_connect = old.bt_auto_connect;
    clean.bt_route_mic = old.bt_route_mic;
    clean.bt_route_voice = old.bt_route_voice;
    clean.bt_route_music = old.bt_route_music;
    clean.bt_route_sounds = old.bt_route_sounds;
    clean.bt_stereo_enabled = old.bt_stereo_enabled;
    clean.bt_stereo_low_latency = old.bt_stereo_low_latency;
    clean.native_timers = old.native_timers;
    clean.alarm_button_only = old.alarm_button_only;
    clean.alarm_repeat = old.alarm_repeat;
    clean.maintenance = old.maintenance;
    clean.watchdog = old.watchdog;
    clean.stt_strip_fillers = old.stt_strip_fillers;
    clean.stt_strip_events = old.stt_strip_events;
    clean.led = old.led.clone();
    clean.night = old.night.clone();
    clean.modes = old.modes.clone();
    clean.limits = old.limits;
    clean.no_stats = old.no_stats;
    clean
}
