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
runs. It needs a public GitHub release with these files, or it says there is
nothing to install yet:

- `bloodrun-macos-arm64.tar.gz` and `bloodrun-linux-x86_64.tar.gz`, each holding
  one file called `bloodrun`
- `SHA256SUMS`, made with `shasum -a 256 *.tar.gz > SHA256SUMS`

Publish the first release before the site goes online.

## Hosting

The build needs the whole repository, because it reads `docs/`.

- **Cloudflare:** root directory `site`, build command `node build.mjs`, output
  directory `dist`. `public/_headers` sets the caching.
- **Vercel:** root directory `site`, and keep "Include source files outside of the
  Root Directory" on. The rest is in `vercel.json`.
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
