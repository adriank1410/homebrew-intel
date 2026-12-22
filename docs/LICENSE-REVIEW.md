# Redistribution review

## NCSA and Tor (2026-09-08)

The University of Illinois/NCSA Open Source License permits source and binary
redistribution, including modified and commercial versions. Redistributions must
retain copyright notices, conditions and disclaimers. Contributor/institution
names must not be used to imply endorsement without permission.

Reference: https://opensource.org/license/ncsa

The unchanged Homebrew Tor 0.4.9.12 recipe declares BSD-2-Clause, BSD-3-Clause,
MIT and NCSA. Its upstream source archive was downloaded from
https://dist.torproject.org/tor-0.4.9.12.tar.gz and matched the recipe SHA-256
`c0d307c9dcdaee4848a8ca53e9d6c4ec92823e4f30be12790b0fbddfc6515f5b`.
The top-level `LICENSE` contains the component notices, including the NCSA text
for `src/ext/mulodi4.c` (also offered under MIT).

NCSA is admitted to the permissive-license policy. This does not waive its notice
requirements or admit other licenses. The source bundle retains the original
source archive unchanged. Homebrew copies top-level license metadata into the
installed keg before bottling. Candidate validation before independent testing
and publication requires the bottled `LICENSE` to match the upstream file,
including all component notices. Its SHA-256 is pinned in
`policy/config.json` under `required_license_notices`; missing or changed notices
block publication until the new upstream text is reviewed.
Adding Tor to the candidate list does not guarantee that its dependency build
and independent installation tests will pass.

## Source-required licenses (2026-09-09)

Standard archive recipes may be built when their SPDX expression consists only
of reviewed permissive terms and the configured GPL, LGPL, AGPL, MPL, GFDL
without invariant sections, libtiff, or libpng terms. For `any_of`, one fully
supported branch is sufficient. Every branch of `all_of` must be supported.
License exceptions are admitted only as exact configured `LICENSE WITH
exception` pairs; an unknown term or exception still requires a recipe-specific
review pinned to its formula hash.

For a source-required result, publication requires a source bundle containing
the exact Homebrew recipe, every main/resource/patch archive reported by the
pinned Homebrew source collector, captured Go/Cargo build inputs, and an index
binding those files to their hashes and provenance. License and notice files
found inside supported tar, ZIP, lzip, zstd, and 7z archives are copied into the
bundle without extracting into the filesystem. Exact-revision Git sources and
their submodules are exported with pinned immutable commit identities.
Exact-revision Subversion sources are exported at the pinned revision.
Candidate validation rejects missing notices, changed
notice bytes, links, special files, traversal names, unindexed files, or an
index that does not match the bottle record. Raw patch resources remain in the
bundle but are not treated as archives.

This profile covers standalone bottles whose complete build inputs are captured.
It does not decide the separate obligations of a later application that embeds
or links these packages. Collection covers recipe-declared archives, pinned Git
and Subversion exports, and Go/Cargo caches. A recipe using another undeclared downloader needs
specific collection support before its bundle can be described as complete.

Primary license texts and guidance:

- GNU GPL 2.0 and 3.0: https://www.gnu.org/licenses/old-licenses/gpl-2.0.en.html and https://www.gnu.org/licenses/gpl-3.0.en.html
- GNU LGPL 2.1 and 3.0: https://www.gnu.org/licenses/lgpl-2.1.html and https://www.gnu.org/licenses/lgpl.html
- GNU AGPL 3.0: https://www.gnu.org/licenses/agpl-3.0.html
- GNU FDL 1.3: https://www.gnu.org/licenses/fdl-1.3.en.html
- Mozilla Public License 2.0: https://www.mozilla.org/MPL/2.0/
- SPDX libtiff and libpng 2.0 texts: https://spdx.org/licenses/libtiff.html and https://spdx.org/licenses/libpng-2.0.html

## Additional installed license families (2026-09-09)

The installed inventory also uses named SPDX licenses beyond the common
permissive and GNU families. They are admitted through the same source-required
path when their terms require attribution, notices, source availability, or
preservation of modification information. The source bundle keeps the complete
upstream archive, the exact Homebrew recipe and patch archives, copied upstream
notices, and build instructions. Public-domain declarations (`CC-PDDC` and
`blessing`) have no source-publication condition and remain permissive terms.
Homebrew's `public_domain` pseudo-token stays in the source-required profile so
composite archives still carry their surrounding component notices.

This covers APSL, EPL, EUPL, GFDL 1.3, the named BSD/HPND/MIT variants,
ImageMagick, Info-ZIP, OpenLDAP, OpenSSH, Ruby, Tcl, Unicode, and the other
explicit identifiers in `source_required_license_tokens`. An Apache 2.0 license
with the LLVM exception is accepted only as that exact configured pair.

The current unusual recipes have concrete accompanying material:

- `unzip` 6.0 is visibly modified by the Ubuntu patch archive listed in its
  recipe. Both original archives and the recipe are shipped, so recipients can
  identify every change. Its generated `BUILDING.txt` explicitly marks the
  binary as a Homebrew-patched build rather than an unmodified Info-ZIP release.
- `telnet` uses Apple's tagged `remote_cmds` and `libtelnet` archives without a
  source patch. Their sources and APSL/BSD notices accompany the bottle.
- `qt@5` keeps the complete Qt source archive and every Homebrew patch. This
  preserves the GFDL-covered documentation, including any invariant-section or
  cover-text declarations present in that exact release, alongside the modified
  source.

`nmap` remains the single inventory expression represented by Homebrew as
`cannot_represent`. Its Nmap Public Source License permits standalone source and
binary distribution when the corresponding source and license accompany it,
but the symbolic metadata does not identify that license. It should use a
formula-hash-pinned source-required exception, rather than treating every future
`cannot_represent` formula as NPSL. The current recipe builds standalone Nmap,
does not bundle Npcap, and its source bundle records the small Homebrew packaging
changes. Reference: https://nmap.org/npsl/

The 2026-10-14 review refreshes that exact exception for core commit
`83d6e753a35f8572863e53b9d73de1797d5020b2`: Nmap `7.991_1`, formula SHA-256
`a89ce9706632ebd88561c8ec32da8ab561813deaf8e388fe13ba94dfb11c7c11`.
Compared with the previously reviewed recipe, revision 1 migrates from OpenSSL 3
to OpenSSL 4, updates upstream bottle metadata, and declares network access for
the existing formula test. The source URL and SHA-256 remain unchanged:
`https://nmap.org/dist/nmap-7.991.tar.bz2`,
`a5d507f29437bef3bedd4771ff9aaa8fc1c2a109ddba1f5b1cf12027456929be`.
The verified archive contains NPSL 0.95 in `nmap-7.991/LICENSE`; section 11 permits
linking with any OpenSSL version. Standalone packaging and the source/notice
publication requirements remain unchanged. A later recipe hash still requires
a new review.

The 2026-10-18 review refreshes that exception again for core commit
`652f016237dc92ce3f1faa9e3af85017657fce75`: Nmap `7.992`, formula SHA-256
`00a1d74c9e243d46184a8b5e8537f8ff4200b0928f78e8898545383475a820f7`.
The recipe drops revision 1 with the version bump, switches `ndiff` from
`python@3.14` to `python@3.15`, and keeps OpenSSL 4 plus the macOS SDK libpcap.
It still passes `--without-nmap-update` and `--without-zenmap` and does not
bundle Npcap. The verified archive is
`https://nmap.org/dist/nmap-7.992.tar.bz2`,
`0c12660eddbf7eabeff6996cb0c044a4eadf2bb0c6fbcb340d6cf72b1caee402`.
`nmap-7.992/LICENSE` is byte-identical to `nmap-7.991/LICENSE`: NPSL 0.95,
whose section 11 permits linking with any OpenSSL version. A later recipe hash
still requires a new review.

The 2026-11-13 review refreshes that exception again for core commit
`f3756358aef6cf4b82302d0efa5c68614b60661e`: Nmap `7.993`, formula SHA-256
`75ebf9e178c521a5ce5723abdd6a7f89519b301eee784e729f8ec1101102d03a`.
The recipe bumps the source archive, updates official bottle metadata, and
moves the existing Subversion `head` URL into a `head` block that adds
`autoconf` as a build dependency. Install flags stay the same: OpenSSL 4,
`python@3.15` for ndiff, the macOS SDK libpcap, `--without-nmap-update` and
`--without-zenmap`, and no Npcap bundle. The verified archive is
`https://nmap.org/dist/nmap-7.993.tar.bz2`,
`270e55f04915bfcecb5db8feb959d4c5ba86a48c094520a4f1c07571e1c79c59`.
`nmap-7.993/LICENSE` is byte-identical to `nmap-7.992/LICENSE`: NPSL 0.95,
whose section 11 permits linking with any OpenSSL version. The exception now
stores that reviewed license as `license_file` `nmap-*/LICENSE` (the path is
slash-anchored, so `*` does not match a nested `LICENSE`) and
`license_sha256`
`9d9a9a763c0e6145172cfe7d8483e23b38ce60b6c79a82e4894242917bdae6d3`.

When a later recipe hash no longer matches the pinned exception, CI may
auto-renew it only if the source archive checksum matches the new recipe and
the configured license file is bit-identical to that stored hash. The planner
records the renewal in its step summary. If the source checksum cannot be
verified, the license bytes differ, the path is missing or not unique, or the
exception has no stored license hash, the current behaviour applies: the root
is skipped and a new review is required.

Additional primary texts:

- EUPL 1.2: https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32017D0863
- APSL 1.0: https://spdx.org/licenses/APSL-1.0.html
- Info-ZIP: https://spdx.org/licenses/Info-ZIP.html
- OpenLDAP 2.8: https://spdx.org/licenses/OLDAP-2.8.html
- OpenSSH: https://spdx.org/licenses/SSH-OpenSSH.html
- ImageMagick: https://imagemagick.org/script/license.php

## ExifTool README license notice (2026-10-22)

Homebrew `exiftool` 13.55 declares `any_of: ["Artistic-1.0-Perl",
"GPL-1.0-or-later"]`, so its bottle follows the source-required profile. The
upstream archive `Image-ExifTool-13.55.tar.gz`
(`5f4c81d34ad406538c2871ad72dbfceb5d9b412b2f16cbbeb4d712d270846667`) has no
LICENSE or COPYING file. Its only license statement is the "COPYRIGHT AND
LICENSE" section of `Image-ExifTool-13.55/README` ("Copyright 2003-2026, Phil
Harvey ... same terms as Perl itself (either the Perl Artistic License or
GPL)"). That section is pinned in `policy/config.json` under
`source_license_notice_members` and is copied into the source bundle as the
main-archive notice.

2026-12-04 review for 13.65: upstream archive `Image-ExifTool-13.65.tar.gz`
(`bf3b7b3ab7da81a22245f53b77929cddcb1c5d22aeb9d77bb55905e265338b01`, matching
the Homebrew formula) still has no LICENSE or COPYING file. The "COPYRIGHT AND
LICENSE" section of `Image-ExifTool-13.65/README` is byte-identical to 13.55
(same copyright line, same Perl terms: Artistic License or GPL); the README
diff only touches the supported-file-type table, the version in the install
example, and two new config/args file entries.

The pin now uses the version-independent path `Image-ExifTool-*/README` and
the SHA-256 of that section only
(`45bea85115bba5cdc50680cbdd4f359ef745e66b7b238fdffdd28cd196d70225`), taken
from the heading "COPYRIGHT AND LICENSE" up to (but not including) the
following heading "DISTRIBUTION FILES", after normalizing newlines and
trailing spaces. A later ExifTool release with the same license text passes
without a pin renewal. A missing member, a non-unique match, missing section
markers, or a change in the license text still blocks the build until the new
text is reviewed. Exact-path pins that hash a whole member remain valid for
other formulae.

## ISC-Veillard and libxml2 (2026-12-22)

Homebrew now declares `libxml2` as `all_of: ["MIT", "ISC-Veillard"]` instead of
`MIT`. The review covers core commit `e69b908eab851dcc9e7c93dd0c20ef4a979c4b19`,
formula SHA-256
`5d0c0433cb53d8c7cc5acd8224a86c8ff856d93a25be4fe09bf78b11f81ee993`, and the
archive `https://download.gnome.org/sources/libxml2/2.15/libxml2-2.15.4.tar.xz`,
whose SHA-256 matched the recipe:
`98087fd181d9070724f3fbc65c7377db03038eb92bd882374daff44940138821`.

`ISC-Veillard` permits use, copying, modification and distribution for any
purpose with or without fee, provided that the copyright notice and the
permission notice appear in all copies. SPDX describes it as the ISC grant with
a different disclaimer; it is not OSI-approved. In the 2.15.4 archive its text
occurs only in the headers of `dict.c` and `list.c`, with different copyright
lines. Both files are compiled into the library. The top-level `Copyright` file
holds the MIT text and refers to those two files for the other notices without
reproducing them. `timsort.h`, also compiled in, is MIT with its own copyright
holders; its notice too is carried only by the source archive.

For that reason the token is source-required rather than permissive. The
published source bundle must then pass validation and contain the unchanged
upstream archive, including both headers. The bottle's own `Copyright` file does
not carry the ISC-Veillard text. This admits only the exact SPDX identifier; at
the time of review `libxml2` is the only homebrew-core formula that uses it.

Reference: https://spdx.org/licenses/ISC-Veillard.html
