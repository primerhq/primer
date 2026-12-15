# Release notes

A file named after a release tag (for example `v1.2.3.md`) becomes that
release's GitHub Release notes when the release workflow publishes its page.
Without one, GitHub generates the notes from the merged pull requests
instead. Merge the file (on `main`, or on the branch an `images_tag` rerun
dispatches from) before dispatching the release that needs it.
