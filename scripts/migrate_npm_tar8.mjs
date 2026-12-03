// Temporary compatibility patch for the pinned npm release. Remove when npm
// bundles a supported patched tar release. See the v8 migration table:
// https://github.com/isaacs/node-tar/blob/main/README.md#upgrading-from-version-7
// Only the archive call sites change; npm's integrity and filtering stay intact.
import { createHash } from 'node:crypto'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const root = process.argv[2]
if (!root) throw new Error('Usage: node migrate_npm_tar8.mjs <npm root>')
const version = path => JSON.parse(readFileSync(join(root, path), 'utf8')).version
if (version('package.json') !== '11.19.1' || version('node_modules/tar/package.json') !== '8.1.0') {
  throw new Error('Refusing to patch any other npm/tar version')
}
const edits = [
  [
    "lib/commands/stage/download.js",
    "2db24308b3221cb1a0260c654961727c648c4490d8910c0c10c1f4c24e0546c5",
    [
      [
        "  async #readManifestFromTarball (tarballData) {\n    let manifestJson\n    const stream = tar.t({\n      onentry (entry) {\n        if (entry.path === 'package/package.json') {\n          const chunks = []\n          entry.on('data', c => chunks.push(c))\n          entry.on('end', () => {\n            manifestJson = JSON.parse(Buffer.concat(chunks).toString())\n          })\n        } else {\n          entry.resume()\n        }\n      },\n    })\n    // node-tar uses Minipass which processes synchronously on .end()\n    stream.end(tarballData)\n    if (!manifestJson) {\n      throw new Error('Could not read package.json from tarball')\n",
        "  async #readManifestFromTarball (tarballData) {\n    let manifestJson\n    await tar.t({\n      input: tarballData,\n      async onentry (entry) {\n        if (entry.path === 'package/package.json') {\n          manifestJson = JSON.parse(await entry.text())\n        }\n      },\n    })\n    if (!manifestJson) {\n      throw new Error('Could not read package.json from tarball')\n"
      ]
    ]
  ],
  [
    "lib/utils/tar.js",
    "6d53ea7bf72553d9b96ab41eb2cbe7f2012ad786798f9f850dde9a1618e74fff",
    [
      [
        "\n  // reads contents of tarball\n  const stream = tar.t({\n    onentry (entry) {\n      totalEntries++\n",
        "\n  // reads contents of tarball\n  await tar.t({\n    input: tarball,\n    onentry (entry) {\n      totalEntries++\n"
      ],
      [
        "    },\n  })\n  stream.end(tarball)\n\n  const integrity = ssri.fromData(tarball, {\n",
        "    },\n  })\n\n  const integrity = ssri.fromData(tarball, {\n"
      ]
    ]
  ],
  [
    "node_modules/libnpmdiff/lib/untar.js",
    "945beeab5e36f3f0097570fb52767e51b1dd0fb5b214c32ac3028f71ea37a9f2",
    [
      [
        "// files and refs are mutating params\n// filterFiles, item, prefix and opts are read-only options\nconst untar = ({ files, refs }, { filterFiles, item, prefix }) => {\n  tar.list({\n    filter: (path, entry) => {\n      const fileMatch = () =>\n        (!filterFiles.length ||\n",
        "// files and refs are mutating params\n// filterFiles, item, prefix and opts are read-only options\nconst untar = async ({ files, refs }, { filterFiles, item, prefix }) => {\n  await tar.list({\n    input: item,\n    onEntry: async entry => {\n      const path = entry.path\n      const fileMatch = () =>\n        (!filterFiles.length ||\n"
      ],
      [
        "        let content\n        try {\n          content = entry.concat()\n        } catch (e) {\n          /* istanbul ignore next */\n",
        "        let content\n        try {\n          content = Buffer.from(await entry.bytes())\n        } catch (e) {\n          /* istanbul ignore next */\n"
      ],
      [
        "    },\n  })\n    .on('error', /* istanbul ignore next */ e => {\n      throw e\n    })\n    .end(item)\n}\n\n",
        "    },\n  })\n}\n\n"
      ],
      [
        "\n  for (const i of arr) {\n    untar({\n      files,\n      refs,\n",
        "\n  for (const i of arr) {\n    await untar({\n      files,\n      refs,\n"
      ]
    ]
  ],
  [
    "node_modules/libnpmdiff/lib/tarball.js",
    "ff15dbdd5bacdeff5500c6ef220808958e59a04af45e39d584c21743a53b9ea0",
    [
      [
        "    )\n    .then(files =>\n      tar.c(tarCreateOptions(manifest), files).concat()\n    )\n\n",
        "    )\n    .then(files =>\n      new Response(tar.c(tarCreateOptions(manifest), files)).arrayBuffer().then(Buffer.from)\n    )\n\n"
      ]
    ]
  ],
  [
    "node_modules/node-gyp/lib/install.js",
    "f0a0017fec48692a8eb8922b6eaff8d12f4a4eb1af4e42f23efa3e8797dff2c3",
    [
      [
        "                log.verbose('content checksum', filename, checksum)\n              }),\n              tar.extract({\n                strip: 1,\n                cwd: tarExtractDir,\n",
        "                log.verbose('content checksum', filename, checksum)\n              }),\n              async input => tar.extract({\n                input,\n                strip: 1,\n                cwd: tarExtractDir,\n"
      ]
    ]
  ],
  [
    "node_modules/pacote/lib/dir.js",
    "185f5bc3ec548b1a6adfe963e4ed2275159e3654b6ca0d136a45671bf642c0df",
    [
      [
        "const runScript = require('@npmcli/run-script')\nconst tar = require('tar')\nconst { Minipass } = require('minipass')\nconst Fetcher = require('./fetcher.js')\n",
        "const runScript = require('@npmcli/run-script')\nconst tar = require('tar')\nconst { Readable } = require('node:stream')\nconst { Minipass } = require('minipass')\nconst Fetcher = require('./fetcher.js')\n"
      ],
      [
        "        return packlist(this.tree, { path: this.resolved, prefix, workspaces })\n      })\n      .then(files => tar.c(tarCreateOptions(this.package), files)\n        .on('error', er => stream.emit('error', er)).pipe(stream))\n      .catch(er => stream.emit('error', er))\n",
        "        return packlist(this.tree, { path: this.resolved, prefix, workspaces })\n      })\n      .then(files => Readable.fromWeb(tar.c(tarCreateOptions(this.package), files))\n        .on('error', er => stream.emit('error', er)).pipe(stream))\n      .catch(er => stream.emit('error', er))\n"
      ]
    ]
  ],
  [
    "node_modules/pacote/lib/fetcher.js",
    "97dbf9a402ad3329c517aa35928da4c115a2e3a77b51f513729a8e253ee1144a",
    [
      [
        "  }\n\n  #extract (dest, tarball) {\n    const extractor = tar.x(this.#tarxOptions({ cwd: dest }))\n    const p = new Promise((resolve, reject) => {\n      extractor.on('end', () => {\n        resolve({\n          resolved: this.resolved,\n          integrity: this.integrity && String(this.integrity),\n          from: this.from,\n        })\n      })\n\n      extractor.on('error', er => {\n        log.warn('tar', er.message)\n        log.silly('tar', er)\n        reject(er)\n      })\n\n      tarball.on('error', er => reject(er))\n    })\n\n    tarball.pipe(extractor)\n    return p\n  }\n\n",
        "  }\n\n  async #extract (dest, tarball) {\n    const { Readable } = require('node:stream')\n    const input = new Readable({ read () { tarball.resume() } })\n    tarball.on('error', er => input.destroy(er))\n    tarball.on('data', chunk => { if (!input.push(chunk)) tarball.pause() })\n    tarball.on('end', () => input.push(null))\n    await tar.x({ ...this.#tarxOptions({ cwd: dest }), input })\n    return { resolved: this.resolved, integrity: this.integrity && String(this.integrity), from: this.from }\n  }\n\n"
      ]
    ]
  ]
]
const pending = edits.map(([path, digest, replacements]) => {
  const file = join(root, path)
  let data = readFileSync(file, 'utf8')
  if (createHash('sha256').update(data).digest('hex') !== digest) {
    throw new Error(`Pinned npm source mismatch: ${path}`)
  }
  for (const [old, next] of replacements) {
    if (data.indexOf(old) < 0 || data.indexOf(old) !== data.lastIndexOf(old)) {
      throw new Error(`Ambiguous npm patch location: ${path}`)
    }
    data = data.replace(old, () => next)
  }
  return [file, data]
})
for (const [file, data] of pending) writeFileSync(file, data)
