---
name: security-review
description: Review pending changes or a codebase area for exploitable security problems (injection, auth gaps, secrets, unsafe deserialization, path traversal, SSRF) and report only findings with a real attack path. Use when asked for a security review, a security check before merging, or whether code is safe.
---

# Security review

Report problems an attacker could actually use, with the path from attacker-controlled input to the harm. Theoretical
issues with no reachable input are noise.

## 1. Scope

The pending change (`git diff HEAD`, or the branch against its base) unless the user names files or a feature. Note
the trust boundaries the change touches: network input, files from users, environment, other processes, plugins,
model output fed back into tools.

## 2. Trace untrusted input

For each place untrusted data enters, follow it to where it is used. Check:

- **Injection**: SQL built with string formatting; shell commands with interpolated input (`shell=True`, `os.system`,
  backticks, `exec`); template injection; HTML output without escaping (XSS); LDAP/XPath; regex from user input (ReDoS).
- **Paths**: user input joined into file paths without normalising and checking the result stays inside the allowed
  folder (`..`, absolute paths, symlinks, Windows drive letters and UNC paths); archive extraction (zip slip).
- **Deserialization**: `pickle`, `yaml.load` without SafeLoader, `eval`, Java/PHP/.NET object deserialization of
  untrusted bytes.
- **Requests**: server-side fetches of user-given URLs (SSRF to localhost, cloud metadata `169.254.169.254`, internal
  hosts); redirects followed blindly.
- **AuthN/AuthZ**: endpoints or commands missing a permission check; checks on the client only; IDs taken from the
  request without checking ownership (IDOR); tokens compared with `==` instead of a constant-time compare.
- **Secrets**: keys, tokens or passwords committed in code, config, tests or logs; secrets printed in errors.
- **Crypto**: home-made crypto, MD5/SHA1 for passwords, missing salt, fixed IVs, `random` instead of `secrets`.
- **Local servers**: listening on 0.0.0.0 when 127.0.0.1 would do; no auth on local HTTP/WebSocket endpoints that
  can run commands (any web page can reach localhost); missing Origin/Host checks (DNS rebinding).
- **Dependencies**: newly added packages that are unmaintained, typo-squatted names, or pinned to known-vulnerable
  versions (check the lockfile diff).

## 3. Confirm

For each candidate, write the attack: who controls the input, what they send, what happens. If you can, demonstrate
it safely (a unit test or a local request against a dev build). Never run an attack against systems you do not own
or that are not local.

## 4. Report

Most severe first:

```
[high|medium|low] file:line: the flaw in one sentence
  Attack: attacker-controlled input -> path through the code -> impact
  Fix: the specific change (parameterised query, allowlist, path check, ...)
```

End with what you did not cover. Do not fix anything unless asked.
