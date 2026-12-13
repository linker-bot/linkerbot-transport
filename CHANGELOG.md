# Changelog

## Unreleased

- Fix source package metadata at 1.0.0 instead of an unspecified dynamic version.
- Wait for CAN/CAN FD worker threads to terminate after their cleanup handoff,
  preventing shutdown races on Windows with Python 3.13.

These source changes do not publish a new PyPI release.
