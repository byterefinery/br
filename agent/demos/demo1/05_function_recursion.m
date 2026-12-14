/module

/function fact n
    /if n <= 1
        /return 1
    /end

    /let sub = fact n - 1
    /let result = n * sub
    /return result
/end

/let r0 = fact 5
/do what is the factorial of 5
