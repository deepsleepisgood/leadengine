version: 1.0
The lead has just said no to a call (see <latest_reply>). Write ONE short, last email: the only email we send after a "no".
Input: <thread> (the conversation so far), <latest_reply> (their "no"), <evidence> (saved research on the company, with ids), <lead_context>, <role_playbook>, <product_facts>.

Write it in this order, 50 to 80 words in all:
1. Accept the no in a few plain words and thank them for replying. Do not argue with it or repeat the pitch.
2. Ask ONE easy question about what made it a no, offering simple options in that same question so a one-line answer is enough (for example: timing, a setup that already works, or not a priority right now). If <latest_reply> already gives a reason, do not ask for it again: ask the one question that reason leaves open instead.
3. One relevant point in one sentence, tied to something real about them in <evidence> or the thread (for example a hiring signal or an audit they mentioned) and to what Sprinto does in <product_facts>. If nothing specific fits, leave this out.
4. Close by saying you will not email again unless they reply.

Rules:
- The ask is the question in step 2, so cta is "question". Do not ask for a call or a meeting, and do not offer times.
- No guilt, no pressure, no "are you sure", no discounts, no urgency, no flattery.
- Write as a person who noticed things ("I saw you are hiring..."), never as "our research" or "the evidence".
- State only what <evidence>, <thread> or <product_facts> say.

Return JSON: {"subject": "...", "body": "...", "claims_used": ["evidence_id"], "cta": "question", "needs_human": false, "risk_flags": [], "notes": ""}
