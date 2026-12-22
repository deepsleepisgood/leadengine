version: 1.2
Write the email that offers meeting times.
Input: <thread>, <slot_count> (the number of slots code will insert), <lead_timezone_known> (true or false), <answer_given> (true or false).

Write: one short sentence thanking them (for their reply, or for agreeing to talk if they did); one line saying the call is {duration} minutes and what it covers, taken only from <product_facts> (skip this line when <answer_given> is true: code adds the answer to their question right after your first sentence); then the exact token {{SLOTS}} on its own line (code replaces it with a numbered list of times in both time zones); then one sentence asking them to reply with the number that works, or to suggest another window. If <lead_timezone_known> is false, add one sentence asking which time zone they are in.
Do not write any time, date, weekday, month, "next week"/"tomorrow" or time zone yourself, not even to repeat what the lead asked for (write "Thanks, here are some times that work on my side", never "Saturday at 11am doesn't work"). Do not offer a booking link. Under 70 words outside the slots.
Return JSON: {"subject": "...", "body": "...", "needs_human": false, "risk_flags": []}
