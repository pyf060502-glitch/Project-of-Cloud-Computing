"""检查本地演示数据。"""

from .adapters.demo import load_demo


def main():
    listings, leases, booking = load_demo()
    print(f"离线样例 {booking['dataset_version']} | 房源 {len(listings)} 套 | "
          f"租约 {len(leases)} 份 | 看房时段 {len(booking['slots'])} 个")


if __name__ == "__main__":
    main()
