/module

/function make_adder n
    /function adder x
        /return x + n
    /end

    /return adder
/end

/let adder = make_adder 10
/let r0 = adder 5
/let r1 = adder 100

/do what are r0 and r1