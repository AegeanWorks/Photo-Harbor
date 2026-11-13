# Performance

Measured on the development PC (SATA SSD, Python 3.14, localhost; Wi-Fi is slower than all of these, so on a phone the network sets the pace):

| Operation | Result |
|---|---|
| Upload of a 1 GB video, hashed and fsynced | 188 MB/s |
| Download of a 1 GB video | 535 MB/s |
| `has` re-hash of a 1 GB video | 1.2 s |
| Import of 200 x 5 MB from disk | 97 MB/s |
| Re-import of the same 200 files | under 0.1 s, nothing read |
| Photo page, month filter, people list with 50,000 photos | 5-32 ms |
| Name search across 50,000 photos | 12 ms |
| One person's photo page, month list, status, search (50,000 photos) | 10-33 ms |
| One person's page 45,000 photos deep | about 150 ms |
| Password check at sign-in | about 40 ms |
