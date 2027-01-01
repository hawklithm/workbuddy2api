# CodeArts Agent international accounts

In the local account manager, choose **Add account → CodeArts Agent → Site → International (ap-southeast-1)**, then sign in through the browser. Complete Huawei Cloud international sign-in in that browser. The authorization URL carries `site=intl` and returns to the international CodeArts portal. This setting belongs to each CodeArts account; the CodeBuddy `--global` CLI flag does not select it.

Mainland and international accounts can coexist. Existing accounts without site metadata remain mainland accounts and retain their IDs and routes. Re-login starts on the account's saved site. Authorizing another cloud identity keeps the original account and routes. Desktop links infer the site from the supported desktop session metadata and reject unknown or changed sites; the proxy does not refresh or rewrite desktop credentials.

International requests use `snap-access.ap-southeast-1.myhuaweicloud.com` for identity, enabled models, inference and quota. The model list comes from each account: GLM-5.1 or GLM-5.2 appear only when that account's upstream catalog enables them. There is no fallback to a mainland account or static international entitlement list.

For token packages, the quota panel shows remaining and total tokens, plan name and the period returned by the upstream service. Remaining tokens are derived from `package_token_amount - usage_token_num`; missing or invalid data remains unknown. Trial size and dates are not hardcoded. Mainland credit packages keep their existing display.

Daily check-in is reported as unsupported on the international site. Manual and automatic check-in do not send a claim for those accounts.

Browser credentials use the existing encrypted storage and renewal safeguards. The shared STS token endpoint remains unchanged; authorization and refresh keep the account's saved site. See [renewal behavior](codearts-renewal.md).

This addition has offline coverage for site selection, persistence and refresh, mixed-account requests, token quota, unsupported check-in and the admin UI. International browser sign-in and inference have not been verified with a real account in this change.

Protocol references: [international site and quota observations](https://github.com/magpie-community/plugins/issues/998), [international browser sign-in observations](https://github.com/magpie-community/plugins/issues/1090).
