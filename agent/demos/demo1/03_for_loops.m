/module

/let total = 0

/for i in range(5)
    /let total = total + i
/end

/for i in range(2, 6)
    /let total = total + i * 2
/end

/let numbers = [3, 1, 4]

/for n in numbers
    /let total = total + n
/end

/for a, b in [[1, 2], [3, 4]]
    /let total = total + a * b
/end

/let store the final total in result

/do what is the final total