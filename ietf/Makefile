# Build the kvsig Internet-Draft from ../SPEC.md.
#   make            -> build/<docname>.{md,xml,txt,html}
#   make idnits     -> run the IETF idnits checker on the XML
# Needs: python3, kramdown-rfc (gem), xml2rfc (pip), and npx for idnits.
DOCNAME := $(shell sed -n 's/^docname:[[:space:]]*//p' draft.yaml)
B := build

all: $(B)/$(DOCNAME).txt $(B)/$(DOCNAME).html

$(B)/$(DOCNAME).md: ../SPEC.md draft.yaml abstract.md build.py
	python3 build.py ../SPEC.md --out $(B)

# kramdown-rfc still emits some RFCXML v2 elements; xml2rfc --v2v3 converts
# them, so the submitted XML is clean v3.
$(B)/$(DOCNAME).xml: $(B)/$(DOCNAME).md
	cd $(B) && kramdown-rfc --v3 $(DOCNAME).md > $(DOCNAME).raw.xml
	xml2rfc --v2v3 $(B)/$(DOCNAME).raw.xml -o $@

$(B)/$(DOCNAME).txt: $(B)/$(DOCNAME).xml
	xml2rfc --v3 --text $< -o $@

$(B)/$(DOCNAME).html: $(B)/$(DOCNAME).xml
	xml2rfc --v3 --html $< -o $@

idnits: $(B)/$(DOCNAME).xml
	npx --yes @ietf-tools/idnits@3.3.0 $<

clean:
	rm -rf $(B)

.PHONY: all idnits clean
