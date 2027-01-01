# Vendored: openddil_labels

- Repo: openddil-contracts
- Path: lib/python/openddil_labels/
- Commit: ee5bd3b on branch `feat/holder-scoped-widening-on-site-door` (PR #85, not yet merged)

Byte copies, without the `vectors/` directory, except that the module
docstrings of __init__.py, admission.py, lk1.py, lk2.py and model.py no longer
name the library's internal design and spec files; their code is unchanged. Do
not edit here; change the library and re-copy. The scripts never call
`load_policy`, so the library's lazy yaml import is never reached.
`policy_from_data`, which they do call, runs the same checks.

sha256 of each file:

- __init__.py 3eb688646be1ef8aa43f89c9593e4ecbb59adc0c86f1b4d695dba0222af44db8
- admission.py 4e438615c3bd78a30331cec6a193b2ccd54ca34179caa9e7dbaff7765f34ab17
- door.py 98696cdf78b9ab611919ca613289a0d215ebff79aedb7191bb877c105551cc39
- downgrade.py 928e15b7fc03e504d24d12d6114cb410e290f950504ab12ce0802aa1e0811dfa
- lk1.py 5cf93bd80e4ef2082f0781f47dc0299e0517014f407c9cac7082243670eac821
- lk2.py e7f12cac90816246f25e9bc14fdf9a8287ce9a061bf1037225ba88dc0f910a3a
- model.py 4438977521040afd5824a19e6bcc72ad0a0068b84ea9d0b5feda58f91d63d2e4
- pdp.py 7da2b1ddda70da1542752c5c27b9d65540350e26fc1c42a01aabd2df4c314270
- policy.py faab0fbd2df4a509831703e4eda80e8444bda4a3daafc1198fbefac9bc50a418
- rollup.py 62f3f07e951b4fb94eb85606470d9beeae5852b524b1e09738bf4cf846504fa5
- rollup_vectors.py 4fa8a974b4bba2ab15939dab65cdd7466fd995f4f5e57b5f70b49f7ab9ded862
- stamp.py 86cb0aa8120ff56f69011c0e677582a5474d9da9233b250d5f0200d2e119fd8d
