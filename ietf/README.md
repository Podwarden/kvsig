# The kvsig Internet-Draft

`SPEC.md` at the repository root is the only source of the specification
text. This folder turns it into an IETF Internet-Draft, so the website, the
repository and the IETF version never drift apart.

- `draft.yaml`: the draft's front matter (title, docname, author, intended
  status).
- `abstract.md`: the abstract.
- `build.py`: adapts `SPEC.md` to kramdown-rfc. It drops the preamble, adds
  the BCP 14 boilerplate, removes section numbers, turns `[RFCnnnn]` into
  citations and the References section into the reference lists, and makes
  relative links absolute.
- `Makefile`: `make` builds the `.txt` and `.html` with kramdown-rfc and
  xml2rfc; `make idnits` runs the IETF checker.

CI (`.github/workflows/ietf.yml`) builds the draft and runs idnits on every
pull request that touches `SPEC.md` or `ietf/`, and uploads the rendered
draft as an artifact.

## Before the first submission

1. **Name the draft.** Done: `draft-petrov-kvsig-00`, author Ingvar Petrov
   (PodWarden). An individual draft is named after its first author's
   surname; `author` and `docname` are in `draft.yaml`.
2. **Rights and patents.** Submitting grants the IETF Trust a licence to the
   text, under the Trust Legal Provisions. Any patent or application known to
   cover the technique must be disclosed (BCP 79). PodWarden holds none and
   has applied for none (confirmed 2026-12-04), so there is nothing to
   disclose.
3. **Submit.** Create an account on <https://datatracker.ietf.org/>, upload
   the `.xml` at <https://datatracker.ietf.org/submit/>, and confirm from the
   author email address. Revisions go up as `-01`, `-02` and so on, and each
   one expires after 185 days.
4. **Find it a home.** Ask the ART area DISPATCH list which working group, if
   any, should take the work up.
