---
name: indeed
hosts: [indeed.com, smartapply.indeed.com]
---
Untested guide. Indeed's terms forbid automated applying and Indeed may restrict the account: keep volume low.

The browser profile is already signed in to Indeed (the person did that once by hand). If a sign-in page appears,
do not sign in: finish with status needs_user and say "Indeed session expired: run ap login".

On the job page, the button "Apply now" (or "Easily apply") opens Indeed's own application, usually at
`smartapply.indeed.com`. A button "Apply on company site" leaves Indeed: follow it and apply on that site instead,
following that site's rules.

Indeed's application is a wizard: contact information, then the resume step, then employer questions, then
"Review your application". On the resume step choose "Upload a resume" (or the "Upload" option) and attach the
resume file; do not use the Indeed resume. Some steps ask about relevant experience: pick the most recent matching job
from the CV or skip if optional. Press "Continue" after each step and read the page again.

A Cloudflare or "verify you are human" check of any kind, including a box to tick: Never click, tick or otherwise touch it, not even a single checkbox: call request_human_help naming the check; the person does it. If it returns not solved, finish with needs_user, blocked_by captcha.

The last step is "Review your application"; its control "Submit your application" sends it. Report ready on that step
with that control's selector.

After sending: Indeed shows "Your application has been submitted!".
