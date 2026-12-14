/module

# Function `make_adder`
/function make_adder n
    # Function `adder`
    /function adder x
        /function adder2 y
            /return x + y + n
        /end

        /return adder2
    /end

    /return adder
/end

# Function `apply_twice`
/function apply_twice (f: function, x: int) -> function
    /let once = f(x)(x)
    /let twice = f(once)(once)
    /return twice
/end

/let add5 = make_adder(5)
/let r0 = apply_twice(add5, 10)

/do what is r0
