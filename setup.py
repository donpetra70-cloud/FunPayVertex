"""
Установщик зависимостей FunPay Vertex.

Ставит пакеты из requirements.txt в текущий Python.
Запуск:  python setup.py
(рекомендуется предварительно создать и активировать venv на Python 3.11)
"""
import os
import subprocess
import sys


def install_requirements() -> None:
    req = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
    if not os.path.exists(req):
        print("requirements.txt не найден рядом с setup.py.")
        sys.exit(1)
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-U", "-r", req])


if __name__ == "__main__":
    install_requirements()
