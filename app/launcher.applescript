-- tvcast.app launcher
-- Double-click: starts tvcast in the background and opens its page.
-- Drop videos or folders on the icon (or use Open With): plays them on the TV.
-- Quit from the Dock (or the power button on the page): stops tvcast.

property port : "8099"
property logFile : "~/Library/Logs/tvcast.log"

on run
	startServer()
	openPage()
end run

on reopen
	startServer()
	openPage()
end reopen

on open theItems
	set startedNow to startServer()
	set args to ""
	repeat with f in theItems
		set args to args & " --data-urlencode " & quoted form of ("path=" & POSIX path of f)
	end repeat
	try
		set reply to do shell script "curl -s -m 60 -X POST" & args & " http://127.0.0.1:" & port & "/api/open"
	on error errMsg
		set reply to errMsg
	end try
	if reply does not contain "\"ok\": true" then
		display notification my errorText(reply) with title "tvcast couldn't play that"
	end if
	if startedNow then openPage()
end open

on idle
	-- Quit the app when tvcast stops (e.g. the power button on the page).
	if not serverUp() then quit
	return 5
end idle

on quit
	try
		do shell script "curl -s -m 4 -X POST -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:" & port & "/api/quit"
	end try
	continue quit
end quit

on openPage()
	do shell script "open http://127.0.0.1:" & port & "/"
end openPage

on serverUp()
	try
		do shell script "curl -s -m 1 http://127.0.0.1:" & port & "/api/ping | grep -q tvcast"
		return true
	on error
		return false
	end try
end serverUp

-- Returns true if it had to start tvcast, false if it was already running.
on startServer()
	if serverUp() then return false
	set scriptPath to POSIX path of (path to resource "tvcast.py")
	set cmd to "PY=; for p in /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do " & ¬
		"[ -x \"$p\" ] && PY=\"$p\" && break; done; mkdir -p ~/Library/Logs; cd ~; " & ¬
		"nohup \"$PY\" -u " & quoted form of scriptPath & " --no-browser --port " & port & ¬
		" > " & logFile & " 2>&1 < /dev/null &"
	-- (only the python process is backgrounded, with every stream redirected,
	--  so "do shell script" returns at once instead of waiting for tvcast to exit)
	do shell script cmd
	repeat 60 times
		if serverUp() then return true
		delay 0.25
	end repeat
	set logTail to do shell script "tail -n 8 " & logFile & " 2>/dev/null || true"
	display alert "tvcast didn't start" message logTail as critical
	tell me to quit
	error number -128
end startServer

on errorText(reply)
	set AppleScript's text item delimiters to "\"error\": \""
	if (count of text items of reply) > 1 then
		set msg to text item 2 of reply
		set AppleScript's text item delimiters to "\""
		set msg to text item 1 of msg
	else
		set msg to reply
	end if
	set AppleScript's text item delimiters to ""
	if msg is "" then set msg to "tvcast isn't responding."
	return msg
end errorText
