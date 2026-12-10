# Test Data

The obituary ground-truth set (real deceased owners and named heirs) is NOT in this public repo. It lives locally at `tests/fixtures_private/obituary_ground_truth.json`, which is gitignored. `src/obituary_experiment.py` and `test_ancestry.py` read it from there and stop with a message if it is absent. Never commit real people's names, phones or addresses as test data; use fictional values (555-01xx numbers).
