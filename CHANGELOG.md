# Changelog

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
