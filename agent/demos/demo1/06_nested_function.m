/module

/function outer x
    /function double y
        /return y + y
    /end

    /let d = double x
    /return d + 1
/end

/let r0 = outer 21

/do what is r0