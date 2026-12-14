/module

/function apply_twice(f, x)
    /let once = f(x)
    /let twice = f(once)
    /return twice
/end

/function inc(n)
    /return n + 1
/end

/let r0 = apply_twice(inc, 5)
/let r1 = apply_twice(inc, 100)

/do what are r0 and r1
