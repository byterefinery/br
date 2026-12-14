/module

/function add (a, b: int = 20) -> int
    /let sum = a + b
    /return sum
/end

/function sub (a: int = 10, b: int = 20) -> int
    /return a - b
/end

/let r0 = add 2 3
/do what is r0

/let r1 = add 10
/do what is r1

/let r2 = sub 20 30
/do what is r2

/let r3 = sub b = 30
/do what is r3
