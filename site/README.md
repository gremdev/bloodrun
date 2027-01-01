# bloodrun.dev

The home page and docs. Plain static files, built by one Node script with nothing
to install. None of it goes into the app.

```sh
cd site
node build.mjs           # build into dist/
node build.mjs --serve   # also serve http://localhost:4321 and rebuild on change
```

It needs Node 20.11 or newer. The build stops if a link inside the site is broken
or a docs page is missing from the menu.

## Where things are

- `../docs/pages_*.blood`: the app's own manual. The site reads it from there, so
  `/help` and the site always say the same. Change those pages there.
- `pages/`: docs pages that exist only on the site, such as Install and Privacy.
- `src/`: the home page, the docs layout, styles and scripts.
- `data/`: pictures of the real app, stored as text and colours.
- `public/`: copied as they are.
- `build.mjs`: the menu and page titles.

## Releases

`public/install.sh` is what `curl -fsSL https://bloodrun.dev/install.sh | sh`
runs. It downloads from the newest public GitHub release, so publish the first
one before the site goes online. Until then it says there is no download yet.

Releases are made on a Mac with Apple silicon, not on GitHub's machines. Change
`APP_VERSION_TEXT` in `core/paths.blood` (the only place the version is written),
commit and push it, then run `release/make.sh --draft`. It builds both downloads,
runs every test on macOS and in a Linux container, and puts the files in a draft.
Publish it as a normal release: that creates the tag, and the install script skips
drafts and pre-releases. Without `--draft` nothing is uploaded.

It needs Blood, the GitHub CLI and Apple's `container` tool
(`brew install container`).

## Hosting

The build needs the whole repository, because it reads `docs/`.

- **Cloudflare Pages:** root directory `site`, build command `node build.mjs`, output
  directory `dist`. `public/_headers` sets the caching.
- **Your own server:** build, copy `dist/` and serve it. With Caddy:

  ```
  bloodrun.dev {
      root * /srv/bloodrun
      file_server
      header /assets/* Cache-Control "public, max-age=31536000, immutable"
      handle_errors {
          rewrite * /404.html
          file_server
      }
  }
  ```
