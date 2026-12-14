"""
Установка зависимостей информационной системы учета медосмотров.
Запуск: python install_dependencies.py
"""

import subprocess
import sys

PACKAGES = [
    "PyQt6>=6.6",
    "psycopg2-binary>=2.9",
    "cryptography>=42.0",
]

def main():
    command = [sys.executable, "-m", "pip", "install", *PACKAGES]
    print("Установка необходимых библиотек...")
    subprocess.check_call(command)
    print("\nУстановка завершена.")

if __name__ == "__main__":
    main()
