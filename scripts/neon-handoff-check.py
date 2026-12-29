#!/usr/bin/env python3
"""Offline handoff checklist. Accepts boolean attestations, never connects to a device or keychain."""
import argparse
import json
from pathlib import Path
import re
import sys
import unittest

CHECKS = {
    "owner_backup_verified": "Нет проверенной отдельной резервной копии владельца",
    "mini_profile_verified": "Не подтверждён перенос данных владельца на Мини",
    "midi_identity_verified": "Физически не подтверждено, что обслуживается Миди",
    "pair_off": "Стереопара не отключена",
    "home_unlinked_persisted": "Выход из личного дома не подтверждён после входа и перезапуска",
    "personal_data_cleared": "Очистка всех личных профилей, памяти, аккаунтов и данных плагинов не подтверждена",
    "legacy_restore_artifacts_absent": "Не исключено восстановление прежнего профиля из старых снимков или отложенных операций",
    "personal_home_controls_absent": "Остались подключения или полномочия управления прежним умным домом",
    "pc_and_browser_plugins_absent": "Плагины ПК или браузера не удалены",
    "wifi_after_reboot": "Wi-Fi после холодного старта не проверен",
    "vpn_after_reboot": "VPN после холодного старта не проверен",
    "voice_and_music_after_reboot": "Обычные голосовые функции и музыка не проверены",
    "alice_account_decided": "Не решено, кому принадлежит аккаунт Алисы и подписка",
    "three_distinct_private_ids_configured": "Не подтверждены три разных личных ID",
    "bot_private_only_verified": "Бот может получать сообщения в чужих группах",
    "three_private_chats_started": "Не все три участника начали личный чат с ботом",
    "fourth_sender_denied": "Отказ четвёртому пользователю не проверен",
    "recipient_text_and_image_verified": "Не проверена адресация текста и изображения для каждого получателя",
    "separate_bot_and_token_verified": "Не подтверждён отдельный родительский бот",
    "new_panel_password_verified": "Не подтверждён отдельный пароль панели",
    "family_supervisor_verified": "Не подтверждена совместимая программа запуска и локальное восстановление",
    "stable_bootstrap_clean": "Первый Stable ещё не имеет чистой исходной точки без старой транзакции",
    "first_family_install_and_rollback_verified": "Не испытаны первый переход Stable и возврат на месте",
    "independent_network_verified": "Миди не проверена в независимой сети",
}


def evaluate(facts):
    if not isinstance(facts, dict) or set(facts) != {"schema_version", "model", "checks"}:
        raise ValueError("Нужны только schema_version, model и checks без личных данных")
    if type(facts["schema_version"]) is not int or facts["schema_version"] != 1 or facts["model"] != "midi":
        raise ValueError("Неверная схема или модель")
    checks = facts["checks"]
    if not isinstance(checks, dict) or set(checks) != set(CHECKS):
        raise ValueError("Перечень проверок неполон либо содержит неизвестные поля")
    if any(type(value) is not bool for value in checks.values()):
        raise ValueError("Проверки принимают только true или false")
    return [message for key, message in CHECKS.items() if not checks[key]]


def template():
    return dict(schema_version=1, model="midi", checks=dict.fromkeys(CHECKS, False))


class HandoffTests(unittest.TestCase):
    def test_unknown_and_false_never_pass(self):
        facts = template()
        self.assertEqual(len(evaluate(facts)), len(CHECKS))
        facts["checks"] = dict.fromkeys(CHECKS, True)
        self.assertEqual(evaluate(facts), [])
        for key in CHECKS:
            facts["checks"][key] = False
            self.assertEqual(evaluate(facts), [CHECKS[key]])
            facts["checks"][key] = True

    def test_private_data_and_string_booleans_refused(self):
        facts = template()
        facts["checks"]["pair_off"] = "true"
        with self.assertRaises(ValueError):
            evaluate(facts)
        facts = template()
        facts["bot_token"] = "synthetic-placeholder"
        with self.assertRaises(ValueError):
            evaluate(facts)
        facts = template()
        del facts["checks"]["stable_bootstrap_clean"]
        with self.assertRaises(ValueError):
            evaluate(facts)

    def test_actual_lua_contract_accepts_named_numeric_allowlist(self):
        # Inspect the actual source contract. This test does not execute Lua or contact Telegram.
        root = Path(__file__).resolve().parents[1]
        lua = (root / "jarvis/core/src/plugins/testdata/telegram/main.lua").read_text()
        start = lua.index("local function parse_allowed()")
        end = lua.index("local function api_url", start)
        parser = lua[start:end]
        self.assertIn('tostring(jarvis.settings.allowed_users or "")', parser)
        self.assertIn('string.gmatch(raw, "%-?%d+")', parser)
        synthetic = "мама=101, папа=102, брат=103"
        self.assertEqual(re.findall(r"-?\d+", synthetic), ["101", "102", "103"])
        process = lua[lua.index("local function process_message"):lua.index("local function process_message") + 1800]
        self.assertIn("allow[from_id] or allow[chat_id]", process)

    def test_sale_wifi_contract_requires_explicit_account_decision(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "jarvis/core/src/web/sale_prep.rs").read_text()
        self.assertIn("reset_wifi: req.reset_wifi || req.reset_alice", source)
        items = source.split("const WIPE_JARVIS_ITEMS:", 1)[1].split("];", 1)[0]
        self.assertIn('"settings.json"', items)
        # The routine also clears plugin data, so it cannot be treated as a selective VPN-preserving reset.
        self.assertIn('remove_path(&data_dir.join("plugins-data")', source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("facts", nargs="?", type=Path)
    parser.add_argument("--template", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(HandoffTests)
        return 0 if unittest.TextTestRunner().run(suite).wasSuccessful() else 1
    if args.template:
        print(json.dumps(template(), ensure_ascii=False, indent=2))
        return 0
    if args.facts is None:
        parser.error("Укажите файл обезличенных проверок или --template")
    try:
        if args.facts.stat().st_size > 32 * 1024:
            raise ValueError("Слишком большой файл")
        blockers = evaluate(json.loads(args.facts.read_text()))
    except (OSError, ValueError):
        print("Файл проверок неполон или имеет недопустимый формат", file=sys.stderr)
        return 2
    for blocker in blockers:
        print("- " + blocker)
    if blockers:
        print("Передача не подтверждена. Это проверка отметок, не диагностика устройства.")
        return 1
    print("Все отметки заполнены. Их достоверность и физическое состояние устройства проверяются отдельно.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
