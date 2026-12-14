/module

/function make_multiplier factor
    /function multiply x
        /return x * factor
    /end

    /return multiply
/end

/let double = make_multiplier 2
/let triple = make_multiplier 3
/let r0 = double 20
/let r1 = triple 15

/do what are r0 and r1