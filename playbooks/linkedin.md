---
name: linkedin
hosts: [www.linkedin.com]
---
Written for this project. LinkedIn changes its pages often: read the page, don't rely on fixed selectors.

The browser is already signed in to LinkedIn as the candidate. If a sign-in page, "Join LinkedIn" wall or security
check appears, do not sign in and do not type any password: call request_human_help for a security check, or finish
with needs_user, blocked_by login, for a sign-in page.

Open the job address given. The job's top card shows its apply control. Decide which kind it is:

1. "Easy Apply" (a button labelled Easy Apply): the application is a dialog on LinkedIn. Click it.
2. "Apply" with an arrow, or "Apply on company website": the application is on the employer's site. Click it; it
   opens the employer page (often in a new tab: use browser_tabs to find it). Wait for it to load, then finish
   with status redirected and put that page's address in external_url. Do not fill the employer's form here.
3. "No longer accepting applications", or no apply control: finish with job_closed. "Applied" / "Application
   submitted" shown on the card: finish with already_applied.

The Easy Apply dialog is a short wizard (usually 2-6 steps) with a progress bar:
- Contact info: LinkedIn prefills name and email. Set the phone country code and number from the profile if empty;
  pick the candidate's email if there is a choice.
- Resume: LinkedIn may preselect an older resume. Upload the resume file given to you ("Upload resume") and make
  sure it is the one selected (its radio/checkbox ticked). Upload the cover letter only if a cover letter field
  exists.
- Additional questions: years of experience with a skill (work it out from the resume), yes/no questions, dropdowns,
  location ("City" typeahead: type the city, pick the suggestion). Follow the answer rules. A number field wants
  digits only.
- Work authorization, sponsorship and demographic questions: from the profile.
- Each step has "Next" (or "Review"). LinkedIn marks missing required fields in red under the field: read the page
  after each click and fix them before going on.
- "Follow <company>" checkbox on the review step: untick it.

Report ready on the final "Review your application" step, whose button "Submit application" sends it. Give a CSS
selector that matches only that button (e.g. `button[aria-label="Submit application"]`). Never click it yourself.
Do not click "Dismiss", "Discard" or "Save" on the dialog.

After sending (done by the code): LinkedIn shows "Your application was sent to <company>" or "Application sent".
