from .config import Settings
from .store import ClickHouseStore


def main():
    store = ClickHouseStore(Settings())
    try:
        store.migrate()
    finally:
        store.close()


if __name__ == "__main__":
    main()
