def add(a: float, b: float) -> float:
    """Return the sum of two numbers."""
    return a + b


def demo1() -> None:
    a, b = 2, 3
    print(f"{a} + {b} = {add(a, b)}")


if __name__ == "__main__":
    demo1()
