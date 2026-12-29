#!/usr/bin/env python3
"""Open a short-lived owner enrollment on this Mac, without putting the secret
on a command line, on the clipboard, in a file, or in the HTTP request URL."""
import argparse
from pathlib import Path
import re
import subprocess
import sys

OPEN_SAFARI = r"""ObjC.import('AppKit')
function run() {
 const space=$.NSWorkspace.sharedWorkspace
 const safari=space.URLForApplicationWithBundleIdentifier('com.apple.Safari')
 if (!safari || !safari.path) throw Error('Safari unavailable')
 const input=$.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
 const value=ObjC.unwrap($.NSString.alloc.initWithDataEncoding(input,$.NSUTF8StringEncoding)).trim()
 if(!/^[a-zA-Z0-9_-]{43}$/.test(value)) throw Error('Invalid invitation')
 const url=$.NSURL.URLWithString('https://midi.belouscloud.ru/_access/#enroll='+value)
 if (!url || !url.host) throw Error('Bad address')
 const cfg=$.NSWorkspaceOpenConfiguration.configuration
 cfg.activates=true
 space.openURLsWithApplicationAtURLConfigurationCompletionHandler($([url]),safari,cfg,null)
 $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.7))
 return 'ok'
}"""


def main():
    parser = argparse.ArgumentParser(description="Создать ключ доступа к Миди в Safari")
    default = Path(__file__).resolve().parent.parent / "work/neon-pki/tools/vps.conf"
    parser.add_argument("--ssh-config", type=Path, default=default)
    args = parser.parse_args()
    conf = args.ssh_config.resolve()
    if not conf.is_file() or conf.stat().st_mode & 0o077:
        raise RuntimeError("Нужен закрытый файл SSH владельца. Сохраните соседнюю папку work.")
    ssh = ["/usr/bin/ssh", "-F", str(conf), "-o", "BatchMode=yes",
           "-o", "StrictHostKeyChecking=yes", "neon-family"]
    issued = subprocess.run(ssh + ["runuser -u neon-gate -- /usr/local/libexec/neon-gate invite"],
                            capture_output=True, timeout=25)
    if issued.returncode or not re.fullmatch(rb"[A-Za-z0-9_-]{43}", issued.stdout.strip()):
        raise RuntimeError("Не удалось получить приглашение. Проверьте доступ владельца к VPS.")
    launched = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", OPEN_SAFARI],
                              input=issued.stdout, capture_output=True, timeout=15)
    if launched.returncode or launched.stdout.strip() != b"ok":
        raise RuntimeError("Не удалось открыть Safari. Приглашение истечёт через 10 минут.")
    print("В Safari нажмите «Создать ключ доступа» и выберите «Пароли» Apple. Ссылка действует 10 минут.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
        print(str(err) if isinstance(err, RuntimeError) else "Не удалось запустить регистрацию. Проверьте SSH и Safari.", file=sys.stderr)
        sys.exit(1)
