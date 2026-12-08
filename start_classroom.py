"""Подготовить локальную учебную базу и запустить бронирование аудиторий."""
import argparse
import getpass
import sqlite3
import sys
from pathlib import Path

import classroom_auth as auth
import classroom_bookings as bookings
from classroom_web import VERSION, serve


def configure_accounts(database):
    auth.install(database)
    with bookings.database(database) as connection:
        missing = connection.execute(
            "SELECT username FROM account "
            "WHERE id NOT IN (SELECT account_id FROM account_password) ORDER BY id"
        ).fetchall()
    if missing and not sys.stdin.isatty():
        raise ValueError("Настройте пароли учебных учётных записей в интерактивном терминале.")
    for row in missing:
        username = row["username"]
        while True:
            password = getpass.getpass(f"Новый пароль для {username} (12–256 символов): ")
            if not 12 <= len(password) <= 256:
                print("Введите от 12 до 256 символов.")
                continue
            if password != getpass.getpass("Повторите пароль: "):
                print("Пароли не совпадают.")
                continue
            auth.provision(database, username, password)
            break


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--database", type=Path, default=Path(__file__).with_name("classroom.sqlite"))
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--catalog-only", action="store_true", help="Открыть только учебный каталог.")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("Номер порта должен быть от 0 до 65535.")

    try:
        if not args.database.exists():
            bookings.create_fixture(args.database)
        if not args.catalog_only:
            configure_accounts(args.database)
        serve(args.database, args.port, args.catalog_only)
    except KeyboardInterrupt:
        print("\nЗапуск прерван.")
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Не удалось запустить приложение. {error}\n")


if __name__ == "__main__":
    main()
