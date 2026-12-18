# Images-first release

1. Write offline tests for exact CI, draft/tag collision and receipt/registry mismatch.
2. Replace the published-release trigger with manual dispatch on Capado main. Validate
   canonical tag, explicit draft ID and immutable main-history SHA before publishing.
3. Keep the existing reusable build/scan/promotion pipeline; bind its receipt to run and
   attempt. Put the final registry reads and GitHub writes in a separate dependent job.
4. Let the final job create only a missing tag and publish only the matching draft.
   Retry all jobs safely; reject collisions without rewriting tags. Document the UI boundary.
5. Exercise the job helper with fake GitHub and registry APIs, and lint the workflow.
