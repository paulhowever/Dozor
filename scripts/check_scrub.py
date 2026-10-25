#!/usr/bin/env python3
"""
Проверка всей истории репозитория перед публикацией и на каждый пуш.

Смотрит не последнее дерево, а КАЖДЫЙ объект истории и каждое сообщение
коммита: удалённая строка остаётся в истории навсегда, а форк не отзовёшь.

Что ищет:
- данные развёртывания, которые не публикуются: корпус и рубрики;
- имена файлов и слова из закрытого списка — он хранится хешами, чтобы
  проверка не повторяла то, что ищет;
- трейлеры соавторов в сообщениях коммитов;
- публичные IPv4 (кроме диапазонов документации и локальных);
- адреса почты, кроме noreply GitHub и зарезервированных доменов;
- ссылки-приглашения в закрытые чаты Telegram.

Дополнительные слова — через DOZOR_SCRUB_EXTRA (через запятую).
Выход 1 и список находок — если найдено хоть что-то.
"""

import hashlib
import ipaddress
import os
import re
import subprocess
import sys

DATA_PATHS = re.compile(r"^data/(corpus|rubrics)/")
DENY_WORDS = {
    "08e2cfa0b559a94f",
    "0940af49498a5eb7",
    "0f60f7d4d095975b",
    "10182ab855ff7727",
    "141079b5d661f34b",
    "1605473766c5bf21",
    "171a7fbbc6c41c87",
    "252a8f9c09ac353a",
    "2ff43407faa9718f",
    "32c1cf49a2feee26",
    "3ce0e8d75c9a0e75",
    "3ea125d0bff386e6",
    "46a4eebd20d881ec",
    "487b91042c7cf27a",
    "4e2295dd929e424a",
    "51b257673b5a12d1",
    "5226bbfb4b1623ea",
    "54ee10d80a60c08b",
    "55d82311ddc5fee5",
    "57de4cf40144bdf7",
    "5a5110ebe1544b31",
    "5c239868da6b0557",
    "5d72436256ada538",
    "60965168ce762e94",
    "6342718815a72d26",
    "666a44f058078855",
    "734ada67b3696ab5",
    "75e7a734e7d948be",
    "7819927f3253a164",
    "787c317e864c07ee",
    "7a406bf367529f0d",
    "7d3194f79e645c42",
    "7eaf96dbb12b8485",
    "8f3bd8553c61a705",
    "94a168d2da574b00",
    "9c53c074d7ac6a27",
    "a3f94f944708f772",
    "a9e4c73e92d629bf",
    "ac0c54c68ead55d7",
    "b225390a8984c8de",
    "c6067858a9735042",
    "c70eca6b0f88f44d",
    "c857d09db23e6822",
    "c9ad8f2cc1294afa",
    "cdd31d47f1228a19",
    "d298391b07433318",
    "d63516bc98983230",
    "ddb758357660bb8e",
    "e12ce8285efc67c6",
    "e1960c43fd742363",
    "e39178eda2543072",
    "ea302e745e47d31a",
    "ff98a20f04f084c7",
}
DENY_NAMES = {
    "315161dd3154081c",
    "7ad40036854f20bf",
    "86ec294931340f57",
    "b951327c37d8a1ed",
    "bccc86317c281a19",
    "c404dc69b55c0692",
    "e026f56c08dcdea4",
    "e83534df49dd3890",
}
WORD = re.compile(r"\w+")
TRAILER = re.compile(r"(?im)^co-authored-by:")
# Не после «/» и не после буквы: «Chrome/120.0.0.0» — версия, а не адрес.
IPV4 = re.compile(r"(?<![\w./])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
INVITE = re.compile(r"t\.me/(?:\+|joinchat/)[\w-]+")

# Зарезервированные домены (RFC 2606) и noreply GitHub.
ALLOWED_EMAIL = re.compile(
    r"(@users\.noreply\.github\.com|@example\.(com|org|net)|\.(test|example|invalid|localhost))$",
    re.I,
)
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]


def _digest(text: str) -> str:
    return hashlib.sha256(text.lower().encode()).hexdigest()[:16]


def _denied_words() -> set[str]:
    extra = os.environ.get("DOZOR_SCRUB_EXTRA", "")
    return DENY_WORDS | {_digest(w.strip()) for w in extra.split(",") if w.strip()}


def _ip_is_public(text: str) -> bool:
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False  # версии вида 1.2.3.400
    if any(ip in net for net in DOC_NETS):
        return False
    return ip.is_global


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def scan_text(text: str, where: str, denied: set[str], findings: list) -> None:
    for word in set(WORD.findall(text.lower())):
        if _digest(word) in denied:
            findings.append(f"{where}: слово из закрытого списка «{word}»")
    if TRAILER.search(text):
        findings.append(f"{where}: трейлер соавтора")
    for m in IPV4.finditer(text):
        if _ip_is_public(m.group(1)):
            findings.append(f"{where}: публичный IP {m.group(1)}")
    for m in EMAIL.finditer(text):
        if not ALLOWED_EMAIL.search(m.group(0)):
            findings.append(f"{where}: почта {m.group(0)}")
    for m in INVITE.finditer(text):
        findings.append(f"{where}: ссылка-приглашение {m.group(0)}")


def main() -> int:
    findings: list[str] = []
    denied = _denied_words()

    identities = _git("log", "--all", "--format=%H%x00%ae%x00%ce").decode().splitlines()
    for line in identities:
        sha, author, committer = line.split("\0")
        for email in (author, committer):
            if not ALLOWED_EMAIL.search(email):
                findings.append(f"коммит {sha[:7]}: автор или коммиттер с почтой {email}")

    log = _git("log", "--all", "--format=%H%x00%B%x01").decode("utf-8", "replace")
    for record in log.split("\x01"):
        if "\0" not in record:
            continue
        sha, body = record.strip("\n").split("\0", 1)
        scan_text(body, f"сообщение {sha[:7]}", denied, findings)

    # Каждый блоб каждого коммита, с путём, под которым он жил.
    seen = set()
    blobs = []
    for line in _git("rev-list", "--all", "--objects").decode("utf-8", "replace").splitlines():
        sha, _, path = line.partition(" ")
        if not path:
            continue
        if DATA_PATHS.search(path) or any(_digest(p) in DENY_NAMES for p in path.split("/")):
            findings.append(f"путь {path} есть в истории")
        if sha not in seen:
            seen.add(sha)
            blobs.append((sha, path))
    batch = subprocess.run(
        ["git", "cat-file", "--batch"],
        input="".join(f"{sha}\n" for sha, _ in blobs).encode(),
        check=True,
        capture_output=True,
    ).stdout
    pos = 0
    for sha, path in blobs:
        header_end = batch.index(b"\n", pos)
        _, kind, size = batch[pos:header_end].split()
        start, end = header_end + 1, header_end + 1 + int(size)
        pos = end + 1
        if kind == b"blob":
            text = batch[start:end].decode("utf-8", "replace")
            scan_text(text, f"{path} ({sha[:7]})", denied, findings)

    for f in sorted(set(findings)):
        print(f)
    print(f"проверено: {len(blobs)} объектов, находок: {len(set(findings))}", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
