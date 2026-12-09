import argparse

from core.storage import seed

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Загрузка исходных демоданных")
    parser.add_argument("--reset", action="store_true", help="Очистить текущий стенд и загрузить демоданные заново")
    args = parser.parse_args()
    seed(reset=args.reset)
    print("Демо-набор загружен.")
