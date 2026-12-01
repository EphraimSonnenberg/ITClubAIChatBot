# Changelog

## [1.4.0](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.3.3...v1.4.0) (2026-12-01)


### Features

* soundboard sounds, random sound effects and a better Piper voice ([5b0d83c](https://github.com/coolguy1333/ITClubAIChatBot/commit/5b0d83c9f8629d00a59751c41891e63d365b0dc9))
* soundboard sounds, random sound effects and a better Piper voice ([4f2d17d](https://github.com/coolguy1333/ITClubAIChatBot/commit/4f2d17de51028e265fe8e0127737dff52610b67a))

## [1.3.3](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.3.2...v1.3.3) (2026-11-30)


### Bug Fixes

* stop logging a traceback for every port health check ([e6a9dee](https://github.com/coolguy1333/ITClubAIChatBot/commit/e6a9deebefde83f42f9288dd3a9fdb87f8c53ec6))
* stop logging a traceback for every port health check ([05d08b8](https://github.com/coolguy1333/ITClubAIChatBot/commit/05d08b88b7883cd68e3a01efaeba9f0e747e561e))

## [1.3.2](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.3.1...v1.3.2) (2026-11-30)


### Bug Fixes

* keep Steve in voice instead of randomly leaving ([0af578f](https://github.com/coolguy1333/ITClubAIChatBot/commit/0af578f172c71c68a0babdc1b87c3975bd3b1bb4))
* keep Steve in voice instead of randomly leaving ([6f4c6e4](https://github.com/coolguy1333/ITClubAIChatBot/commit/6f4c6e48eb69499c24033f59bd0e5198c43f23f3))

## [1.3.1](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.3.0...v1.3.1) (2026-11-30)


### Bug Fixes

* refuse pasted text that isn't a real API key or bot token ([ae4c784](https://github.com/coolguy1333/ITClubAIChatBot/commit/ae4c784af035696735fd4c258d4824c1c77ea866))
* refuse pasted text that isn't a real API key or bot token ([4c18e74](https://github.com/coolguy1333/ITClubAIChatBot/commit/4c18e749f9a7a0b829802da5f34ca45c21fdffaa))

## [1.3.0](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.2.0...v1.3.0) (2026-11-30)


### Features

* configure each server's channels and personality in the admin UI ([7b07cb1](https://github.com/coolguy1333/ITClubAIChatBot/commit/7b07cb1ec2665684b19959a5f7fa431a78abd9ab))
* per-server channel settings in the admin UI ([0ec1ae6](https://github.com/coolguy1333/ITClubAIChatBot/commit/0ec1ae6079675195d027327cfd5c527c9fbda241))


### Bug Fixes

* drop "anything else?" offers from the end of replies ([0a69e44](https://github.com/coolguy1333/ITClubAIChatBot/commit/0a69e447aaa81361e328d1ea38e6454d8c88d9e3))

## [1.2.0](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.1.2...v1.2.0) (2026-11-30)


### Features

* per-server memory with rolling summaries and per-server personality ([8d69be7](https://github.com/coolguy1333/ITClubAIChatBot/commit/8d69be795cf713555668c902c278625dd1b811a8))
* summarize older messages into lasting per-conversation memory ([67c4f72](https://github.com/coolguy1333/ITClubAIChatBot/commit/67c4f72f637b209a6d3bee6dce324fdc8fc12cfd))


### Bug Fixes

* keep each server's conversations and always-respond channels apart ([7089b28](https://github.com/coolguy1333/ITClubAIChatBot/commit/7089b2855a97b6243d5a062ac8ebaf7c827bc793))

## [1.1.2](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.1.1...v1.1.2) (2026-11-30)


### Bug Fixes

* search first for current-info questions on the local model ([3bf495e](https://github.com/coolguy1333/ITClubAIChatBot/commit/3bf495e8c9b8edbb375b9ddcd7d25eed2fd3a4f6))
* search first for current-info questions on the local model ([5fe974d](https://github.com/coolguy1333/ITClubAIChatBot/commit/5fe974d7f17fa8a02898a400c2e1e0292ec158a5))

## [1.1.1](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.1.0...v1.1.1) (2026-11-30)


### Bug Fixes

* allow one home channel per server in the home channel settings ([5f0d515](https://github.com/coolguy1333/ITClubAIChatBot/commit/5f0d515da45beb601c5c4fce1791020e348321e8))
* also nudge when the local model offers to search or claims no web access ([51b5dff](https://github.com/coolguy1333/ITClubAIChatBot/commit/51b5dff1411cddc8813b634b0a9c40f805a3c513))
* nudge the local model when it promises to search but doesn't ([a98863a](https://github.com/coolguy1333/ITClubAIChatBot/commit/a98863a61caed2ffa20623eae9080960250aa953))
* one home channel per server and nudge the local model to search ([8e3b03e](https://github.com/coolguy1333/ITClubAIChatBot/commit/8e3b03e5b4a4772caf529bb4dbb5f3c5d636e3d5))

## [1.1.0](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.0.1...v1.1.0) (2026-11-30)


### Features

* let the AI search the web and read pages on its own ([6f71edf](https://github.com/coolguy1333/ITClubAIChatBot/commit/6f71edf86fe3c749cd140d733cbcb89d7e711450))
* use the Anthropic SDK for Claude with effort and local fallback ([3d77272](https://github.com/coolguy1333/ITClubAIChatBot/commit/3d77272040c872ad5f71238a352494b676810958))
* web search tools, Claude via the SDK and a never-pay spend guard ([56db97b](https://github.com/coolguy1333/ITClubAIChatBot/commit/56db97b8b4cd63b2c6338e115e13d064eaed5be8))

## [1.0.1](https://github.com/coolguy1333/ITClubAIChatBot/compare/v1.0.0...v1.0.1) (2026-11-30)


### Bug Fixes

* check every redirect hop and pin the checked IP in web access ([22024a7](https://github.com/coolguy1333/ITClubAIChatBot/commit/22024a733451df996967f202a9bac405eb5e31c1))
* only set bindHost with --lan on a new config and keep local changes ([6afeb18](https://github.com/coolguy1333/ITClubAIChatBot/commit/6afeb18340aef2f58cc8f6ebfbccf3feea822449))
* require an admin token and a known Host on the admin API ([54c7713](https://github.com/coolguy1333/ITClubAIChatBot/commit/54c77132d03d1c8cc85a684f0e788ca52f49e60a))
* security fixes for the admin API, web access and setup ([15e81ed](https://github.com/coolguy1333/ITClubAIChatBot/commit/15e81ed25bbb6fc5006d62a1fbec0b03664cfb2e))
* write config.json atomically with mode 600 under one shared lock ([3daa58b](https://github.com/coolguy1333/ITClubAIChatBot/commit/3daa58b9376964aad092fc3eb2477b0bfa098c60))
