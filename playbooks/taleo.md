---
name: taleo
hosts: [taleo.net]
---
Untested guide. Oracle Taleo career sections are slow, multi-page and old.

From the job description page press "Apply Online" (or "Apply"). Taleo asks to sign in or register: if the prompt says
an account is known for this site, sign in with the candidate's email (or the username the page asks for, which is the
email) and `SITE_PASSWORD`. Otherwise choose "New User" / "Register", use the candidate's email as the user name and
`SITE_PASSWORD` as the password, and answer the security questions only if they are optional; required security
questions end the form with status needs_user.

Taleo often asks to accept a privacy agreement first: accept it.

Registration: fields User Name, Password, Re-enter Password, Email, Re-enter Email,
sometimes security questions. Use the email as User Name; if Taleo rejects it, use the first letter of the first
name plus the last name, lowercase (e.g. "jdoe" for Jane Doe). Taleo lists its password rules (6-32 characters, a capital
letter, no character three times in a row, must not contain the user name). SITE_PASSWORD already meets them: if
Taleo still rejects it, do not retry with variations; finish with needs_user, blocked_by login, quoting the rule.

It may offer "Upload a resume to autofill": upload the resume file, then check every autofilled field against the
CV, because Taleo's parser is unreliable.

Pages follow one another with "Save and Continue". Read each page after loading; it can take several seconds. The last
page is "Review and Submit" with a "Submit" button: report ready there.

After sending: "Thank you for applying" or a "Submission completed" page.
