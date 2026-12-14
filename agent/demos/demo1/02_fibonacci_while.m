/module

/let a = 0
/let b = 1
/let fibs = []
/let n = 0

/while n < 10
    /let fibs = fibs + [a]
    /let next = a + b
    /let a = b
    /let b = next
    /let n = n + 1
/end

/let store the sum of all Fibonacci numbers in total

/let store the Fibonacci sequence in r0

/do what rule connects consecutive Fibonacci numbers, and what is the largest number generated
/do divide the larger of a and b by the smaller — which famous constant does this approximate
/do is total odd or even? explain the pattern of odd and even numbers in the sequence
