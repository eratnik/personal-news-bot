"""Create the initial admin from a terminal; never put the password in arguments."""
import getpass
import sqlite3

from app import audit, database, passwords

login = input('Логин администратора: ').strip()
password = getpass.getpass('Пароль администратора (не менее 12 символов): ')
confirmation = getpass.getpass('Повторите пароль: ')
if not login or len(password) < 12 or password != confirmation:
    raise SystemExit('Логин не задан, пароль слишком короткий или пароли не совпадают.')
try:
    with database() as db:
        if db.execute('SELECT 1 FROM users LIMIT 1').fetchone():
            raise SystemExit('Пользователь уже существует; начальная настройка недоступна.')
        cursor = db.execute('INSERT INTO users(login,password_hash,role) VALUES(?,?,?)', (login, passwords.hash(password), 'admin'))
        audit(db, cursor.lastrowid, 'users', cursor.lastrowid, 'create', new={'login': login, 'role': 'admin'})
except sqlite3.IntegrityError:
    raise SystemExit('Не удалось создать администратора.')
print('Администратор создан.')
