# Remove the multi-line vehicle definitions from Demo-01.xml, keeping route envelopes.
/^[[:space:]]*<vehicle[[:space:]]/,/^[[:space:]]*<\/vehicle>[[:space:]]*$/d
