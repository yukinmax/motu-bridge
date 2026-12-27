# Changelog

## [0.12.7](https://github.com/yukinmax/motu-bridge/compare/v0.12.6...v0.12.7) (2026-12-27)


### Bug Fixes

* Report controls the panel map announces again ([#124](https://github.com/yukinmax/motu-bridge/issues/124)) ([3b802ab](https://github.com/yukinmax/motu-bridge/commit/3b802ab4fbbc00197b7a648af486f8e22ea4696e))

## [0.12.6](https://github.com/yukinmax/motu-bridge/compare/v0.12.5...v0.12.6) (2026-12-26)


### Bug Fixes

* Wait longer before the first panel feedback ([#122](https://github.com/yukinmax/motu-bridge/issues/122)) ([0a491f5](https://github.com/yukinmax/motu-bridge/commit/0a491f5079c806f0cc83b100b286492df4e12e0c))

## [0.12.5](https://github.com/yukinmax/motu-bridge/compare/v0.12.4...v0.12.5) (2026-12-26)


### Bug Fixes

* Copy only the dependencies into the image ([#121](https://github.com/yukinmax/motu-bridge/issues/121)) ([944474e](https://github.com/yukinmax/motu-bridge/commit/944474ef310afc1a77c0b0808f185d65a25f8d12))
* Log a count instead of every re-sent control ([#119](https://github.com/yukinmax/motu-bridge/issues/119)) ([55286f6](https://github.com/yukinmax/motu-bridge/commit/55286f66909708a12bbc934f1fcfc7d09f3bf8e3))

## [0.12.4](https://github.com/yukinmax/motu-bridge/compare/v0.12.3...v0.12.4) (2026-12-26)


### Bug Fixes

* Keep a held-up resend from sending old state ([#117](https://github.com/yukinmax/motu-bridge/issues/117)) ([a326ac2](https://github.com/yukinmax/motu-bridge/commit/a326ac29bc2af3ae9e8f0b5c9455a157c4041b19))

## [0.12.3](https://github.com/yukinmax/motu-bridge/compare/v0.12.2...v0.12.3) (2026-12-26)


### Bug Fixes

* Re-send a meter when its multiplier changes ([#115](https://github.com/yukinmax/motu-bridge/issues/115)) ([65edf49](https://github.com/yukinmax/motu-bridge/commit/65edf495e2328669c2bbe7a8be02fefa4c6abbaa))

## [0.12.2](https://github.com/yukinmax/motu-bridge/compare/v0.12.1...v0.12.2) (2026-12-25)


### Bug Fixes

* Skip repeated silent meter frames ([#113](https://github.com/yukinmax/motu-bridge/issues/113)) ([09bb3a5](https://github.com/yukinmax/motu-bridge/commit/09bb3a560d62f398b27f97d8b942590f448288e1))

## [0.12.1](https://github.com/yukinmax/motu-bridge/compare/v0.12.0...v0.12.1) (2026-12-25)


### Bug Fixes

* Send every new meter frame to the panel ([#112](https://github.com/yukinmax/motu-bridge/issues/112)) ([a2776ff](https://github.com/yukinmax/motu-bridge/commit/a2776fff04a807becceb5c1a4cf70c9775eef54a))
* Skip MOTU writes during an outage ([#105](https://github.com/yukinmax/motu-bridge/issues/105)) ([ed4538b](https://github.com/yukinmax/motu-bridge/commit/ed4538b4b69fe6e81d03356d11a4f34f0c10c0eb))

## [0.12.0](https://github.com/yukinmax/motu-bridge/compare/v0.11.3...v0.12.0) (2026-12-17)


### ⚠ BREAKING CHANGES

* the API listens on localhost by default outside Docker; set MOTU_BRIDGE_API_HOST to listen on other interfaces.
* /metrics no longer has the aioprometheus counters; it has http_requests_total instead.

### Bug Fixes

* Default the API host to localhost ([#104](https://github.com/yukinmax/motu-bridge/issues/104)) ([c8cbc4b](https://github.com/yukinmax/motu-bridge/commit/c8cbc4bae5ce1641c1b8ba30550fb3754a912c40))
* Log a missing meter path once ([#100](https://github.com/yukinmax/motu-bridge/issues/100)) ([297df00](https://github.com/yukinmax/motu-bridge/commit/297df0009b753e07cb556462068da361b7115aa1))
* Replace aioprometheus with prometheus_client ([#103](https://github.com/yukinmax/motu-bridge/issues/103)) ([73752d5](https://github.com/yukinmax/motu-bridge/commit/73752d5e2ba9d3005ac921e7bcb9d05e118886d5))

## [0.11.3](https://github.com/yukinmax/motu-bridge/compare/v0.11.2...v0.11.3) (2026-12-16)


### Bug Fixes

* Retry a failed MOTU poll once, then zero meters ([#98](https://github.com/yukinmax/motu-bridge/issues/98)) ([40fb424](https://github.com/yukinmax/motu-bridge/commit/40fb424b12f7654e6afe3d0a19d136aa0c0cc015))

## [0.11.2](https://github.com/yukinmax/motu-bridge/compare/v0.11.1...v0.11.2) (2026-12-15)


### Bug Fixes

* Drop the retry delay from outage warnings ([#96](https://github.com/yukinmax/motu-bridge/issues/96)) ([6fa7122](https://github.com/yukinmax/motu-bridge/commit/6fa71221fd346473dfe351b37bf5137e8f8de38c))
* Log a panel recovery as soon as it is ready ([#96](https://github.com/yukinmax/motu-bridge/issues/96)) ([6fa7122](https://github.com/yukinmax/motu-bridge/commit/6fa71221fd346473dfe351b37bf5137e8f8de38c))

## [0.11.1](https://github.com/yukinmax/motu-bridge/compare/v0.11.0...v0.11.1) (2026-12-15)


### Bug Fixes

* Poll MOTU meters only after the datastore syncs ([#94](https://github.com/yukinmax/motu-bridge/issues/94)) ([29c3709](https://github.com/yukinmax/motu-bridge/commit/29c370972cc4808eb5cd02dd2973486059d2d18b))

## [0.11.0](https://github.com/yukinmax/motu-bridge/compare/v0.10.2...v0.11.0) (2026-12-14)


### ⚠ BREAKING CHANGES

* motu_refresh_retries is removed, and motu_retry_interval is renamed to motu_mutate_retry_interval.
* panel settings have no defaults, and panel_brightness = [leds, oleds] replaces the two brightness keys.

### Bug Fixes

* Clearer 404s for mix URLs that are not a control ([#84](https://github.com/yukinmax/motu-bridge/issues/84)) ([dde49fc](https://github.com/yukinmax/motu-bridge/commit/dde49fc195a864492ac25938147e487b8e8d5091))
* Keep the MOTU polls running after an error ([#88](https://github.com/yukinmax/motu-bridge/issues/88)) ([cba1687](https://github.com/yukinmax/motu-bridge/commit/cba1687222f55f0f1b282c63758ad60ff9f20334))
* Leave unset panel settings to the panel ([#85](https://github.com/yukinmax/motu-bridge/issues/85)) ([fdae7c9](https://github.com/yukinmax/motu-bridge/commit/fdae7c93aaf15383faab7329f14801c5f817adf6))
* Log a MOTU or panel outage once, not on every attempt ([#93](https://github.com/yukinmax/motu-bridge/issues/93)) ([3f88c47](https://github.com/yukinmax/motu-bridge/commit/3f88c47d1f6d583bbc92fc414a94c8ff07abe88c))
* Pass MOTU changes made during an outage to the panel ([#89](https://github.com/yukinmax/motu-bridge/issues/89)) ([ceacdd4](https://github.com/yukinmax/motu-bridge/commit/ceacdd4b79717dbc45f2913d8cc2ac12d8b50327))
* Treat unreadable mix/ctrls specs as read-only ([#82](https://github.com/yukinmax/motu-bridge/issues/82)) ([45ad1f6](https://github.com/yukinmax/motu-bridge/commit/45ad1f6bff5010d407525cd2276a4b788dd813f5))

## [0.10.2](https://github.com/yukinmax/motu-bridge/compare/v0.10.1...v0.10.2) (2026-12-08)


### Bug Fixes

* **deps:** Update the python base image and remove pip ([#81](https://github.com/yukinmax/motu-bridge/issues/81)) ([0596e4f](https://github.com/yukinmax/motu-bridge/commit/0596e4fee758f3bdd09a0c1bf4bcca73be31b595))


### Documentation

* Make the README architecture diagram squarer ([#77](https://github.com/yukinmax/motu-bridge/issues/77)) ([a707d76](https://github.com/yukinmax/motu-bridge/commit/a707d76b01cccfbaf7d473f92b5a11cb3dc3d3ec))

## [0.10.1](https://github.com/yukinmax/motu-bridge/compare/v0.10.0...v0.10.1) (2026-12-07)


### Bug Fixes

* Abort the transport when a graceful close fails ([#60](https://github.com/yukinmax/motu-bridge/issues/60)) ([2410b09](https://github.com/yukinmax/motu-bridge/commit/2410b09206351bffb187bc8cad89f712cc0a8387))
* End a request when the http client closes mid-retry ([#65](https://github.com/yukinmax/motu-bridge/issues/65)) ([d425795](https://github.com/yukinmax/motu-bridge/commit/d425795ee39b4c7b9ada39f7dceb01bda18d9169))

## [0.10.0](https://github.com/yukinmax/motu-bridge/compare/v0.9.0...v0.10.0) (2026-12-05)


### ⚠ BREAKING CHANGES

* panel_connect_retries (MOTU_BRIDGE_PANEL_CONNECT_RETRIES) is removed, and panel_connect_retry_interval (MOTU_BRIDGE_PANEL_CONNECT_RETRY_INTERVAL) is renamed to panel_connect_retry_min_interval (MOTU_BRIDGE_PANEL_CONNECT_RETRY_MIN_INTERVAL).

### Features

* Connect to the panel in the background ([#53](https://github.com/yukinmax/motu-bridge/issues/53)) ([9e4b760](https://github.com/yukinmax/motu-bridge/commit/9e4b76080c8ee841bac52d2ee97644edfdd4d73a))
* Hold live feedback until the controls are reported available ([#50](https://github.com/yukinmax/motu-bridge/issues/50)) ([b49dfc3](https://github.com/yukinmax/motu-bridge/commit/b49dfc36afd3ed40746e6ad11588f4b5f44c9f3a))
* Lower the default startup_timeout to 60 seconds ([#54](https://github.com/yukinmax/motu-bridge/issues/54)) ([69dcaf4](https://github.com/yukinmax/motu-bridge/commit/69dcaf4c49c2df39a9ae3b828819162ce6700877))


### Bug Fixes

* Count a wakeup as sent only when it was written ([#58](https://github.com/yukinmax/motu-bridge/issues/58)) ([30cd528](https://github.com/yukinmax/motu-bridge/commit/30cd528b273b11c60b664d9232eea8929e54b021))
* Drop a panel line over the stream limit instead of ending the request loop ([#58](https://github.com/yukinmax/motu-bridge/issues/58)) ([30cd528](https://github.com/yukinmax/motu-bridge/commit/30cd528b273b11c60b664d9232eea8929e54b021))
* Drop the buffered panel changes when the connection is closed ([#58](https://github.com/yukinmax/motu-bridge/issues/58)) ([30cd528](https://github.com/yukinmax/motu-bridge/commit/30cd528b273b11c60b664d9232eea8929e54b021))
* Ignore a panel write or read that fails after its connection is closed ([#55](https://github.com/yukinmax/motu-bridge/issues/55)) ([aa531bb](https://github.com/yukinmax/motu-bridge/commit/aa531bb082939543ace1c5970c5ff9df3f7e5f83))

## [0.9.0](https://github.com/yukinmax/motu-bridge/compare/v0.8.5...v0.9.0) (2026-12-03)


### Features

* Re-send the feedback when controls appear in the panel map ([#49](https://github.com/yukinmax/motu-bridge/issues/49)) ([a64a0c7](https://github.com/yukinmax/motu-bridge/commit/a64a0c70f983196a1f527485ba7e4156212f5040))


### Bug Fixes

* End the panel loops by cancellation ([#46](https://github.com/yukinmax/motu-bridge/issues/46)) ([faf7c41](https://github.com/yukinmax/motu-bridge/commit/faf7c41a2e060204f5fee1c06a96d059db767dd3))


### Documentation

* Explain how to verify the image ([#41](https://github.com/yukinmax/motu-bridge/issues/41)) ([957192d](https://github.com/yukinmax/motu-bridge/commit/957192d79e515b6577dbe7271ecec1840b5dd16c))

## [0.8.5](https://github.com/yukinmax/motu-bridge/compare/v0.8.4...v0.8.5) (2026-11-30)


### Bug Fixes

* Label the image with the AGPL-3.0-only license id ([#39](https://github.com/yukinmax/motu-bridge/issues/39)) ([60448f8](https://github.com/yukinmax/motu-bridge/commit/60448f8497ddb7eb80be93f516e3bf15d533f5ad))

## [0.8.4](https://github.com/yukinmax/motu-bridge/compare/v0.8.3...v0.8.4) (2026-11-30)


### Documentation

* Add a security policy ([#34](https://github.com/yukinmax/motu-bridge/issues/34)) ([20cc20b](https://github.com/yukinmax/motu-bridge/commit/20cc20be5310a903706fcdab3111c1850dedfc10))
* List docs among the types that bump the patch version ([#36](https://github.com/yukinmax/motu-bridge/issues/36)) ([24ceef7](https://github.com/yukinmax/motu-bridge/commit/24ceef77c060fb679714a45d4f331be43e83d761))

## [0.8.3](https://github.com/yukinmax/motu-bridge/compare/v0.8.2...v0.8.3) (2026-11-30)


### Bug Fixes

* Log and skip a panel change that fails to process ([#28](https://github.com/yukinmax/motu-bridge/issues/28)) ([b8be9bf](https://github.com/yukinmax/motu-bridge/commit/b8be9bfca334754404c1d6c5f24326b3a57be544))

## [0.8.2](https://github.com/yukinmax/motu-bridge/compare/v0.8.1...v0.8.2) (2026-11-30)


### Bug Fixes

* Stop background loops on app shutdown event ([#26](https://github.com/yukinmax/motu-bridge/issues/26)) ([41d43a3](https://github.com/yukinmax/motu-bridge/commit/41d43a30717384a8cdd5d91b53b7bcb5296accb4))

## [0.8.1](https://github.com/yukinmax/motu-bridge/compare/v0.8.0...v0.8.1) (2026-11-28)


### Bug Fixes

* Reject integers too large for a float with 400 ([#21](https://github.com/yukinmax/motu-bridge/issues/21)) ([ce93a08](https://github.com/yukinmax/motu-bridge/commit/ce93a081ac1324f147b289927207a2e6e959e7ae))
* Reject invalid scale and choice types with 400 ([#20](https://github.com/yukinmax/motu-bridge/issues/20)) ([4e57063](https://github.com/yukinmax/motu-bridge/commit/4e5706343f56bb96a4005ee01451eb70e50bd533))
* Store written values at the motu's precision ([#18](https://github.com/yukinmax/motu-bridge/issues/18)) ([c5a72ff](https://github.com/yukinmax/motu-bridge/commit/c5a72ffcffe3c6196a38eb41023d931d6f6e6cc7))

## [0.8.0](https://github.com/yukinmax/motu-bridge/compare/0.7.0...v0.8.0) (2026-11-24)


### ⚠ BREAKING CHANGES

* Require Python 3.14 and build the Docker image on 3.14 ([#15](https://github.com/yukinmax/motu-bridge/pull/15))
