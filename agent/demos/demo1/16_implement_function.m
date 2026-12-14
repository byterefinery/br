/module

/do implement webfetch function (make sure it is recognized as valid browser)
# /let webfetch https://byterefinery.com and store in r0

/do implement sleep function

/while true
  /let webfetch news from https://news.ycombinator.com/ and summarize today's AI sentiment
  /let sleep 10 seconds
  /break
/end
