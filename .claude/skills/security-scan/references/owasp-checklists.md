# OWASP checklists for a manual boundary review

Three lenses, each used only when the diff touches its surface: a web application, an HTTP API,
or code that calls a language model. Every line is a question to answer from reachable code. A
"no" or a "cannot tell" is a finding only once it names an input, a path to a sink and a missing
defense (the four questions of the review checklist); a category name alone proves nothing.
This is a checklist for the current reviewer; it neither starts agents nor replaces a scanner.

The category names and identifiers are OWASP's; the questions are this template's own words.
Read the linked page when a category applies; it holds the attack scenarios and the defenses.

## Web application: OWASP Top 10 2025

Source: <https://owasp.org/Top10/2025/>

- **A01 Broken Access Control.** Does every route and server action check, on the server, that
  this caller may act on this record? Is anything protected only because the UI hides it?
- **A02 Security Misconfiguration.** Are debug modes, default accounts, open CORS, verbose
  errors and missing security headers off in the shipped configuration, not only in development?
- **A03 Software Supply Chain Failures.** Is each new dependency, action or image pinned, from
  its real publisher, and needed? Does the build fetch or run anything unpinned?
- **A04 Cryptographic Failures.** Is sensitive data encrypted in transit and at rest with a
  current library primitive? Is any key, salt or token hard-coded, home-made or logged?
- **A05 Injection.** Does untrusted input reach SQL, a shell, HTML, a template, a path or a URL
  only through a parameterised or encoding API?
- **A06 Insecure Design.** Does the flow itself have a limit an attacker would hit: rate, amount,
  number of attempts, an ownership rule, a step that cannot be skipped?
- **A07 Authentication Failures.** Are sessions rotated at login, expired, and revoked at logout?
  Are password reset, token refresh and multi-factor paths as strict as the login?
- **A08 Software or Data Integrity Failures.** Is anything deserialised, auto-updated or loaded
  from outside without a signature or checksum the code verifies?
- **A09 Security Logging and Alerting Failures.** Do a failed login, a refused access and a
  changed permission leave a log line with who and what, without secrets, that someone is alerted on?
- **A10 Mishandling of Exceptional Conditions.** On an error, a timeout or a partial write, does
  the code fail closed, release what it held and keep internals out of the response?

## HTTP API: OWASP API Security Top 10 2023

Source: <https://owasp.org/API-Security/editions/2023/en/0x11-t10/>

- **API1 Broken Object Level Authorization.** For every identifier taken from the request, is
  ownership checked against the authenticated caller before the read or write?
- **API2 Broken Authentication.** Are tokens validated (signature, expiry, audience) on every
  endpoint, and are login and token endpoints rate limited?
- **API3 Broken Object Property Level Authorization.** Does the response return only the fields
  this caller may see, and does the write accept only the fields this caller may set?
- **API4 Unrestricted Resource Consumption.** Are page size, payload size, upload size, query
  cost and call rate bounded on the server?
- **API5 Broken Function Level Authorization.** Is every administrative or cross-tenant endpoint
  refused to an ordinary caller, whatever the HTTP method?
- **API6 Unrestricted Access to Sensitive Business Flows.** Can a script repeat a flow that costs
  money or stock (sign-up, purchase, booking, invitation) without a limit?
- **API7 Server Side Request Forgery.** When the server fetches a URL a caller supplied, is the
  destination checked against an allow-list after resolution, with redirects refused?
- **API8 Security Misconfiguration.** Same question as A02, for the API gateway, CORS, TLS and
  error bodies.
- **API9 Improper Inventory Management.** Is an old version, a debug route or a staging host
  still reachable, and is each exposed endpoint documented?
- **API10 Unsafe Consumption of APIs.** Is a third party's response validated and bounded like
  user input before it is stored, rendered or passed on?

## Code that calls a language model: OWASP Top 10 for LLM Applications 2025

Source: <https://genai.owasp.org/llm-top-10/>. A 2026 edition is in draft: it reorders the list
and widens "System Prompt Leakage" to hidden context in general. The questions below cover both.

- **LLM01 Prompt Injection.** Is every text the model reads (page, file, issue, tool result,
  retrieved memory) treated as data, with no privileged action taken on its word alone?
- **LLM02 Sensitive Information Disclosure.** Can a secret, another user's data or personal data
  enter the prompt, the logs or the provider's retention? Is the output filtered before display?
- **LLM03 Supply Chain.** Are the model, its adapters, datasets and plugins from a named source
  at a pinned version?
- **LLM04 Data and Model Poisoning.** Can an outsider write to what the model is tuned or
  grounded on, and is that data's origin recorded?
- **LLM05 Improper Output Handling.** Is model output validated and encoded like untrusted input
  before it reaches HTML, SQL, a shell, a path or a package name to install?
- **LLM06 Excessive Agency.** Does each tool the model can call have the narrowest permission,
  and does a destructive or outward-facing action wait for a human yes?
- **LLM07 System Prompt Leakage.** Does anything rely on the system prompt, a tool description
  or a hidden context staying secret? A credential or an access rule never lives there.
- **LLM08 Vector and Embedding Weaknesses.** Does retrieval enforce the caller's access rights
  per document, and can one tenant's content reach another's context?
- **LLM09 Misinformation.** Where a wrong answer costs something, is the output grounded in a
  cited source or checked by code, and is the user told what was not verified?
- **LLM10 Unbounded Consumption.** Are input size, output tokens, tool-call loops and spend per
  caller capped?

## Reporting

Name the lenses used and the ones skipped, with the reason ("no HTTP endpoint in this diff").
A category that does not apply is said in one line, never listed as passed.
