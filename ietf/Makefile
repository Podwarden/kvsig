# Build the kvsig Internet-Draft from ../SPEC.md.
#   make            -> build/<docname>.{md,xml,txt,html}
#   make idnits     -> run the IETF idnits checker on the XML
# Needs: python3, kramdown-rfc (gem), xml2rfc (pip), and npx for idnits.
DOCNAME := $(shell sed -n 's/^docname:[[:space:]]*//p' draft.yaml)
B := build

all: $(B)/$(DOCNAME).txt $(B)/$(DOCNAME).html

$(B)/$(DOCNAME).md: ../SPEC.md draft.yaml abstract.md build.py
	python3 build.py ../SPEC.md --out $(B)

$(B)/$(DOCNAME).xml: $(B)/$(DOCNAME).md
	cd $(B) && kramdown-rfc $(DOCNAME).md > $(DOCNAME).xml

$(B)/$(DOCNAME).txt: $(B)/$(DOCNAME).xml
	xml2rfc --v3 --text $< -o $@

$(B)/$(DOCNAME).html: $(B)/$(DOCNAME).xml
	xml2rfc --v3 --html $< -o $@

idnits: $(B)/$(DOCNAME).xml
	npx --yes @ietf-tools/idnits@3.3.0 $<

clean:
	rm -rf $(B)

.PHONY: all idnits clean
