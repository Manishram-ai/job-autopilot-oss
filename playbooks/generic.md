---
name: generic
when: unknown site
---
This site has no guide of its own. Work it out from the page.

Find the application form. If the job page shows an "Apply" or "Apply now" button, click it. If it opens another site
that is a known applicant system (Greenhouse, Lever, Ashby, Workday, SmartRecruiters, iCIMS, Workable, ...), follow the
rules for that system as you know them.

A form that needs an account: look for "Apply as guest", "Continue without an account" or "Apply without registering"
first and use it when it exists. Otherwise create an account with the candidate's email and the password `SITE_PASSWORD`,
once. If the site emails a code or a link, call `wait_for_email` with the site's domain.

Multi-step wizards: fill each step, press its "Next" / "Continue" / "Save and continue", and read the page again. Report
ready only on the last step, the one whose control sends the application.

If the "application" is an email address to write to, a PDF to download and mail, or an external form that asks only for a
LinkedIn profile, finish with status needs_user and say so.

After sending (done by the code, not you): a page that says the application was received, or an address ending in
`/thanks`, `/confirmation`, `/success` or `/submitted`, is a send. If the form is still there, it was not received.
