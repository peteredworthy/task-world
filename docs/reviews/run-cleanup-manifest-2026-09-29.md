# Run cleanup manifest — 2026-09-29

Approval target: exactly 186 runs listed below, from 225 inspected. Preserve the other 39 runs. 122 selected runs returned a failing graph read endpoint; others have failed/blocked status or recorded driver/recovery failure.

Deletion uses the execution-disabled maintenance API and writes a canonical RunDeleted tombstone. Run records become unavailable. Source events, artifacts, and worktrees remain retained. No graph history is normalized or replayed for disposal. All 186 listed runs were deleted after user approval; every DELETE returned 204 and every subsequent run read returned 404.

Selected statuses: active=40, blocked=73, cancelled=11, failed=3, paused=45, stopping=14.

API columns are graph / topology / regions / final-blockers HTTP status.

| Run ID | Repository | Status | API checks | Additional evidence |
|---|---|---|---|---|
| 0bb77bf5-2896-48a3-a874-cfc7aaf61fff | desktop-test | blocked | 503/503/503/503 | status=blocked |
| 6fda74c5-5186-4de0-97ae-3843e2c08545 | desktop-test | paused | 200/200/200/200 | pause_reason=graph_blocked |
| c095d96e-b614-4ad0-a8b1-9aaec61bd97b | desktop-test | blocked | 503/503/503/503 | status=blocked |
| d81d89ba-80e7-4d1e-84e6-3fc69d5d5472 | desktop-test | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| c3a1cf27-f309-4540-b381-02185297b608 | fixture | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 636ed1ed-102c-4f4e-a49b-d2f27adc161c | r381 | stopping | 200/200/200/200 | observed recovery/liveness exception |
| abcbf7f7-5063-4603-8e56-ab4afedb39b9 | r382 | stopping | 200/503/503/503 | observed recovery/liveness exception |
| 6c5a9c48-ff91-4449-b856-9cc9037587fc | r383 | paused | 200/503/503/503 | pause_reason=graph_driver_crashed |
| fa85254a-201c-46f7-bd23-d9bdada68073 | r383 | stopping | 200/200/200/200 | observed recovery/liveness exception |
| 0694df2d-8272-474e-b66b-554697e510d7 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 07b6b694-ed44-488c-899a-541e108e57c6 | task-world | blocked | 503/503/503/503 | status=blocked |
| 08492906-5580-471b-befc-86bd275e5bf9 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 0b656dce-19b1-4b09-aa24-109dd3d93260 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 0bcc76f8-545b-41e5-baaf-bc5e27263637 | task-world | blocked | 503/503/503/503 | status=blocked |
| 0c053df6-1702-4d67-94de-628a4e2ee256 | task-world | blocked | 503/503/503/503 | status=blocked |
| 0fa83688-e582-4f50-b3d6-8caa22c7528f | task-world | blocked | 503/503/503/503 | status=blocked |
| 1010af96-df86-47b2-8824-5d6269226481 | task-world | cancelled | 200/503/503/503 | Graph API read model unavailable |
| 112d7f64-8f9f-40fe-9f14-c76f04503b5c | task-world | blocked | 503/503/503/503 | status=blocked |
| 138f3ac1-7cf2-424a-9ebb-7daeaaaf1b8d | task-world | blocked | 503/503/503/503 | status=blocked |
| 17002ec3-0239-42fb-9acb-3d8d09789150 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 1c7c7fd6-c8c4-48b0-9d4d-6bd6a00218e8 | task-world | blocked | 503/503/503/503 | status=blocked |
| 2026f97c-bfcf-41d9-9b1d-8c6394945d48 | task-world | cancelled | 503/503/503/503 | observed recovery/liveness exception |
| 2558d649-d27a-4816-b1f6-a68e33e3c59d | task-world | blocked | 503/503/503/503 | status=blocked |
| 25ec1192-c210-4d31-a391-824f1d948283 | task-world | blocked | 503/503/503/503 | status=blocked |
| 277ab91b-2569-4f6b-a3d3-3e0766b30a55 | task-world | blocked | 503/503/503/503 | status=blocked |
| 28d62e16-eff5-496a-aa9b-f360c77af779 | task-world | blocked | 503/503/503/503 | status=blocked |
| 2aa3be3b-7900-49c8-8cc3-06e9b0eb99c6 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 2acb82b5-b58b-4cdf-afb5-0e1793521e20 | task-world | blocked | 503/503/503/503 | status=blocked |
| 2bade738-eb8e-4613-80e8-5673fdc95478 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 2bed8f2f-078f-40d1-9332-18e4c7f73f92 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 2e9da7e4-6beb-4c0c-90ac-aa04202c4bd5 | task-world | blocked | 503/503/503/503 | status=blocked |
| 3155860c-b9c4-401d-a697-e51e1458f051 | task-world | stopping | 503/503/503/503 | Graph API read model unavailable |
| 3183542a-eaf5-4cfc-8a20-ccfec0ccd896 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 32be2af2-60ed-49e6-838f-7a7af651ab53 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 3419d59b-0b45-4701-9992-9c34cf1f6a93 | task-world | blocked | 503/503/503/503 | status=blocked |
| 35c4d760-16f7-44fb-b224-09fad79cb16a | task-world | cancelled | 200/503/503/503 | Graph API read model unavailable |
| 395b07e6-2048-496e-a56f-1d2d213f46f1 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 3a9af7c4-34fc-46bc-8bcf-7bd68630be81 | task-world | cancelled | 503/503/503/503 | Graph API read model unavailable |
| 3c5bfc81-9f0c-4cfb-bab5-cb0877ce86bd | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 3d0fcc75-45c5-4906-bd1a-a832bf44524d | task-world | blocked | 503/503/503/503 | status=blocked |
| 40839c41-316c-4627-a494-1c06ab3c7ded | task-world | blocked | 503/503/503/503 | status=blocked |
| 47030eb5-193d-4ff2-bee6-9c114aaee844 | task-world | blocked | 503/503/503/503 | status=blocked |
| 4729ba3d-bf1b-4011-a10d-595c6d9b9094 | task-world | blocked | 503/503/503/503 | status=blocked |
| 4944cd08-bf5d-403b-bcbc-ce18fd895edf | task-world | blocked | 503/503/503/503 | status=blocked |
| 498f23f3-aadc-4b88-91b0-145ade3dd6f0 | task-world | blocked | 503/503/503/503 | status=blocked |
| 4a147a09-fb6d-46a6-9d5f-2dec0a338c15 | task-world | blocked | 503/503/503/503 | status=blocked |
| 4b4ac901-e0ef-4a7e-ae61-0fc7c8a943d0 | task-world | blocked | 503/503/503/503 | status=blocked |
| 4f143f81-e85f-4d6e-8693-14417562769a | task-world | blocked | 503/503/503/503 | status=blocked |
| 5263df20-a03d-4d5c-8474-c99c7522949b | task-world | cancelled | 503/503/503/503 | Graph API read model unavailable |
| 5268031d-2b1a-415e-bead-7d364c10eb59 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 5785970c-2958-41ef-a0e2-1cf3b8b5ab36 | task-world | blocked | 503/503/503/503 | status=blocked |
| 5c4ae768-e1b4-4fa8-a7c0-bb081521bd78 | task-world | blocked | 503/503/503/503 | status=blocked |
| 62e538cd-5d43-4afe-b8a7-b60df6bf7bdb | task-world | cancelled | 503/503/503/503 | Graph API read model unavailable |
| 64ef3aac-3d8c-4e45-b8b9-f3fba99b9b6c | task-world | blocked | 503/503/503/503 | status=blocked |
| 67dc561c-28fd-439d-9df1-43c8e6695a6d | task-world | blocked | 503/503/503/503 | status=blocked |
| 69a2a41c-55bd-478d-87c4-51930fd057ff | task-world | blocked | 503/503/503/503 | status=blocked |
| 69ce4f7c-d17f-425a-a524-294cc709e9ae | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 6e223228-cdf5-4612-825d-30c6ba07a3ee | task-world | blocked | 503/503/503/503 | status=blocked |
| 7773f4c9-1fb8-46ec-a7b5-5089d225705b | task-world | blocked | 503/503/503/503 | status=blocked |
| 784d9e7d-05f5-4d5e-8d74-6854cbf07c7a | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 7b3016b6-514c-49d0-a76f-52511e3c1277 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 7ba363a0-1da2-494b-ae79-bc358835878d | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 7bd58637-03ad-4817-aed0-4190c149cb08 | task-world | cancelled | 200/503/503/503 | Graph API read model unavailable |
| 80d31f6a-942b-427a-a06b-19ce5d9d50c9 | task-world | blocked | 503/503/503/503 | status=blocked |
| 81c75f6f-2e23-4ab7-b81e-3afef4c7d676 | task-world | blocked | 503/503/503/503 | status=blocked |
| 826daa37-6f9f-4f69-b172-753a8ecbc7e9 | task-world | blocked | 503/503/503/503 | status=blocked |
| 83dafb47-c3aa-4e29-9b79-3b1f9753f5db | task-world | blocked | 503/503/503/503 | status=blocked |
| 841d8911-0dfb-408e-92a3-6ab42b800ae0 | task-world | blocked | 503/503/503/503 | status=blocked |
| 866930c2-74d0-4689-8fa6-732830157d94 | task-world | blocked | 503/503/503/503 | status=blocked |
| 872b3af7-e6e7-4015-af21-c4a17d159d1f | task-world | cancelled | 200/503/503/503 | Graph API read model unavailable |
| 88f46a2e-d094-4b39-9f0c-ba6eb965968e | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 89d5347a-94d8-4881-8448-3dcfdca3f268 | task-world | blocked | 503/503/503/503 | status=blocked |
| 8feabee5-e00b-4490-a3e9-9ef8e342c001 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 961b0f47-4d7f-49fa-b22f-a39f4fc7c56d | task-world | cancelled | 200/503/503/503 | Graph API read model unavailable |
| 963c40bd-938a-4abb-86b6-4e797a4dc96d | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| 9c7569af-5f55-4dc5-b1b1-016a24e8a652 | task-world | blocked | 503/503/503/503 | status=blocked |
| a38efe4a-10d7-4d55-93b4-13b8353e418b | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| a6456194-9a41-4a8f-a98d-1a68abe25f34 | task-world | blocked | 503/503/503/503 | status=blocked |
| a6ad2fdf-a3d4-4074-9ace-4eb5add99404 | task-world | blocked | 503/503/503/503 | status=blocked |
| a8d4f7c5-75fa-40ed-a234-822256b654d7 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| a9b658fa-4442-4ef9-82b5-dbabf2c0857c | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| ab7aa1de-f888-403d-80e1-393f54b31eaa | task-world | blocked | 503/503/503/503 | status=blocked |
| abba86e4-5b6e-459c-a074-63118005cb95 | task-world | blocked | 503/503/503/503 | status=blocked |
| b05722ac-bc76-47b4-b911-2723e5c4e65f | task-world | blocked | 503/503/503/503 | status=blocked |
| b213b5df-b30e-4584-bb6f-a90b8c6ec277 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| b57c201d-fab2-48ba-8c4d-9f51c97be896 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| b5974f52-7f4e-4bce-83ca-bd8baf2b0c6d | task-world | blocked | 503/503/503/503 | status=blocked |
| b8b3be29-c330-4153-85ff-bccd64d0481a | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| b9621fcc-7094-4be1-b526-eb54f302f94a | task-world | blocked | 200/200/200/200 | status=blocked |
| bf6c5efe-69b6-46dd-9045-3cd3af102b50 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| c202dc5c-9c9a-4240-8d12-c4b44109d197 | task-world | blocked | 503/503/503/503 | status=blocked |
| c4902f8e-bd04-407f-b428-392fb8bb9679 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| c499c31a-c519-4abc-a426-0d359fb26c27 | task-world | blocked | 503/503/503/503 | status=blocked |
| c67baf63-91f4-41a0-9159-dac333adbdbd | task-world | cancelled | 503/503/503/503 | Graph API read model unavailable |
| c70efd4e-52af-4088-ac22-79db02c98143 | task-world | failed | 503/503/503/503 | status=failed |
| c76154d3-c0c0-4222-bdb3-28c6b2a16ede | task-world | blocked | 503/503/503/503 | status=blocked |
| cd87998e-0030-4eef-b719-a818896a3f84 | task-world | cancelled | 503/503/503/503 | Graph API read model unavailable |
| d142a850-ca60-4a3f-b0fc-171ca39c5d86 | task-world | blocked | 503/503/503/503 | status=blocked |
| d58bdd11-2c8b-4fc1-aaff-4beda36b6aa3 | task-world | blocked | 503/503/503/503 | status=blocked |
| d75a989a-ebb4-49c0-9344-d48ac6f47063 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| db9f1313-6fa4-4445-855b-f4ecd2e790e0 | task-world | stopping | 503/503/503/503 | Graph API read model unavailable |
| dba654d3-5213-48eb-8af7-6fbec0adf7ad | task-world | blocked | 503/503/503/503 | status=blocked |
| dbd64029-2ed7-442f-9a39-dea475363426 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| dbe0e464-6858-4ec5-8520-da901423cf3b | task-world | blocked | 503/503/503/503 | status=blocked |
| e039991a-0317-4415-b815-63f5998a2ae6 | task-world | blocked | 503/503/503/503 | status=blocked |
| e1e9648d-28a7-4ab2-a300-5ae764ce51e6 | task-world | blocked | 503/503/503/503 | status=blocked |
| e271f2be-6168-4486-a234-f0b048ea22a8 | task-world | failed | 503/503/503/503 | observed recovery/liveness exception; status=failed |
| e2c81109-ea77-496c-9d62-7f35fb17f296 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| e3e47df2-a803-45fb-8f66-51132e997c18 | task-world | blocked | 503/503/503/503 | status=blocked |
| e47f5708-5dde-4087-a83b-8e9e0c9de315 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| e4c168ea-d61a-469b-ae92-127c739557ed | task-world | blocked | 503/503/503/503 | status=blocked |
| ec48265e-345e-4da1-8fe2-984185da058c | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| ee306e4c-0033-4e02-a2a0-4620990dc3f4 | task-world | blocked | 503/503/503/503 | status=blocked |
| f207295f-1ab9-4ea1-9d01-687d489c4dea | task-world | blocked | 503/503/503/503 | status=blocked |
| f218a8db-b763-4ac2-9582-40a8d71886b8 | task-world | blocked | 503/503/503/503 | status=blocked |
| f26fb0f9-2c04-424a-9798-6aeccad90044 | task-world | blocked | 503/503/503/503 | status=blocked |
| f3501792-dbf8-4ce5-b641-719244c8390a | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| f53c77ee-3619-426b-955a-3f8a6fa84e5e | task-world | blocked | 503/503/503/503 | status=blocked |
| f85e3af1-297f-4966-9a5f-51d20c173456 | task-world | active | 503/503/503/503 | observed recovery/liveness exception |
| f9fba1df-1249-4117-9d5f-c530e16fa829 | task-world | blocked | 503/503/503/503 | status=blocked |
| fafa1c28-f745-4a22-bad8-8e4f675e1125 | task-world | blocked | 503/503/503/503 | status=blocked |
| fd2728e8-a2dc-4b17-8c55-c0c031a33471 | task-world | blocked | 503/503/503/503 | status=blocked |
| ff804112-d5cc-4c00-b0ee-979c5e30945b | task-world | blocked | 503/503/503/503 | status=blocked |
| ff93bdb6-d718-4d73-ba5c-1378e6ef1884 | task-world | blocked | 503/503/503/503 | status=blocked |
| 05b71a79-ff79-4845-94fe-3183ec6db045 | task-world-current | active | 200/200/200/200 | observed recovery/liveness exception |
| 0776c70a-29cc-4401-9bbf-3394abb42dcb | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 0900166e-08e7-4914-aa74-1606535a9952 | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| 0e574eaa-8cf5-471c-8849-37623afd3b9c | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 0fd9720b-f117-4686-8195-bda8c089bd43 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 1046ed39-934e-42ce-84c7-f2e29f5b9c61 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 10d9fa2e-7e34-4d3f-9813-1d2b254e17cf | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 171f3532-b758-4aeb-a4e3-ec25559418d1 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 1ae48097-05b7-4c23-b30d-0e3dc7879518 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 1bb308dc-4292-4a1b-a274-49fc4b238d33 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 1c0c1114-caf9-4f6c-ba42-8dbcb0b2abc1 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 25f9be19-30b4-4212-9f4c-14e1f1384874 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 28d4dcb2-d928-428f-b14a-23e18b2074c4 | task-world-current | blocked | 200/200/200/200 | status=blocked |
| 3d5c615f-8cf1-4be0-815b-fca57de4539d | task-world-current | blocked | 200/200/200/200 | status=blocked |
| 4115f418-b361-4c9d-ba79-775a874bb3a4 | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| 437a026d-67ae-46fd-a4e8-36ac2c09a1e5 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 47e07d88-3711-4ef3-a721-d578923fcf19 | task-world-current | stopping | 200/503/503/503 | observed recovery/liveness exception |
| 4f13d4a4-4db0-43b3-8318-480632dd8b8f | task-world-current | blocked | 200/200/200/200 | status=blocked |
| 55b6e44d-3ca0-41ba-8ca7-0f9056e9be0e | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 5d28177d-3d32-4892-83cd-484e022dad86 | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| 5fb7e066-a0f6-4dc3-aa94-edc4ac09540a | task-world-current | blocked | 200/200/200/200 | observed recovery/liveness exception; status=blocked |
| 6ba0ff6d-8347-435f-8969-7037766e5b98 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 6cdd50e2-29d4-4a04-8102-12f6ccc6560a | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 6e7c3ee3-d774-469c-99ca-a59df03e276e | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 7228cd72-2b12-45a2-ba94-57989ad0bc63 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 773d77c0-dd57-468f-856a-5a858c333186 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 78c9b64f-446e-41c2-bc7d-e95da9c367f2 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 7920e68e-d269-4579-a8a0-099e3354acb3 | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| 864d71a3-b088-43e5-ab9b-1dfe3e1df90d | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 86b98d75-540b-4d6a-ba4a-fa35863b2923 | task-world-current | active | 200/503/503/503 | Graph API read model unavailable |
| 8734ae6e-17b4-4fd4-8158-5f219562df70 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 88e54659-4779-4865-8feb-3fb4fe213890 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 8caec177-6dad-4c1d-b865-d080e846fa5b | task-world-current | failed | 200/200/200/200 | status=failed |
| 917a81b5-117c-403b-b344-640696e8d750 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 92bcd76c-be8c-426d-820f-8c635fb9425e | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| 97684818-6a4f-49b3-a0b1-88fd1e60f8e7 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| 99d1cffc-3d2a-4b75-aa61-abb257d6ab8f | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| a790e595-dc15-4ac4-a79b-ae6b4930e6cb | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| a9924f48-d6fc-4bfa-893b-899b8dce72c2 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| b4afba84-6d52-40d5-8566-5d56714d9cb3 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| b660d9b5-e6cc-40fd-a2c6-5006e23ce8de | task-world-current | active | 200/200/200/200 | observed recovery/liveness exception |
| b7e430e1-af51-4121-b2a1-f3df6950abeb | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| bec2a126-ae9c-4f3a-8b14-b995880dc800 | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| c15e02ab-052c-45af-ab65-b3334b2c9ffb | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| c47ebb55-b020-4f46-a697-9f0b929906c2 | task-world-current | active | 200/503/503/503 | Graph API read model unavailable |
| ca8faa94-f22c-4645-aab6-b5d6aca56d4b | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| cb6f3355-58ba-47d0-aeb1-34d879640d09 | task-world-current | active | 200/200/200/200 | observed recovery/liveness exception |
| ccf06b57-8b96-4c07-a5af-fbee16a948a3 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| cd72f306-27f7-4cf2-8213-f770ff78f412 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| cf2358e5-7646-4f42-920a-11083d633c4d | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| d20ff4dd-9cd1-4f29-9df1-d344a0582907 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| d75472ea-6256-408f-a866-14cf92aa3560 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| d8c198a8-04f4-4a61-996a-c2d8e3ee8155 | task-world-current | blocked | 200/200/200/200 | status=blocked |
| dbc0f979-4e5c-40b8-b11f-abfa11da2a46 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| de017b28-eb14-40b1-94c8-2e60f2263b20 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| e8879eca-c101-4dc3-a47d-c5732937e607 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_blocked |
| f186e062-726e-4b46-9540-60432bc11f44 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| f33bd494-0d70-444f-9714-e6852910c063 | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| f9508333-3f48-48b0-910d-a869f2a4fa61 | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |
| fcf9bab9-a8fe-4371-851f-654cecfd63ec | task-world-current | stopping | 200/200/200/200 | observed recovery/liveness exception |
| ff0cf7b8-458c-4c11-be10-ebb4cfe51dcf | task-world-current | active | 200/503/503/503 | Graph API read model unavailable |
| fff4f6b7-bf33-475f-8280-31ff5e1ef7ca | task-world-current | paused | 200/200/200/200 | pause_reason=graph_driver_crashed |

## Post-restart cleanup and fresh test

Normal restart exposed two additional older runs with missing main project roots: `a2a030d5-931e-43dc-b623-7d3acaed628d` and `d91ebbd3-3601-49bb-a92b-c780f5b565c4`. Both were backed up and discarded through maintenance mode, with DELETE 204 and readback 404. Total removed: 188. The original remaining count is now 37; a newly created smoke run makes 38 records.

Backend restored to normal mode: health HTTP 200; maintenance-only discard rejects with 409; no exceptions in the final restart log. Fresh deterministic run `stage3-deterministic-84683087f6aa` completed with exact candidate accepted, seven finalized executions, zero active leases, zero owned processes, and zero pending outbox work.

Fresh live run `da069891-4266-4c59-a887-b7f5abc8c1da` is drafted against the disposable committed smoke project. Graph, topology, regions, and final-blocker endpoints each return HTTP 200. Model execution awaits the operator-selected runner.

## Codex Server / Luna live acceptance

The operator selected Codex Server and Luna 6.0 (`gpt-6-luna`, confirmed in runner discovery). The unconfigured draft was replaced through the API with run `3c94e714-0239-4bec-b2da-3762abb1c476`. Start returned 202 and lifecycle subsequently became active. All three builder attempts failed before model startup with `catalog graph tools require the catalog FastMCP adapter`; the run subsequently paused. This is a current production tool-adapter defect, not historical graph data. Evidence: `/private/tmp/luna-activity.json` and canonical process log.

| Requirement | Acceptance | Status / evidence | Remaining proof |
| --- | --- | --- | --- |
| Modern Codex tool ingress | A worker with a submission contract and catalog tools exports and invokes both through production dispatch | Failed live; independent builder and validator repairing the adapter | Combined-boundary regression and real repeat |
| Fresh Luna execution | Selected Codex Server / gpt-6-luna writes exact artifact, checks pass, verifier accepts, finalizes | Unproven | Fresh live API run and artifact inspection |
| No reintroduced legacy | Modern canonical submission and catalog schemas retained; no historical adapters | Prior cleanup validated | Independent inspection of adapter repair |
| Final regression | Required full suite and static gates pass after final repair | Previous full gate passed before live finding | Repeat gate for repaired scope |

The first modern adapter repair reproduced the error in builder and verifier counterexamples before the fix; independent validation passed 252 related tests afterward. Whole-project Pyright passed. Fresh repeat `bc8873a0-b8e9-4165-b3d2-a6f3398acd06` reached a real Luna turn and produced the exact artifact. Its submission check passed, but staged close delivery failed: `Codex does not own an active turn for staged closure`. The operator API pause applied and readback was paused. The missing ownership was independently traced to the spawned transport being stored only locally while closure read the injected transport. This second production gap requires a spawned subprocess regression and another live repeat; artifact creation alone is not acceptance.

## Final verified outcome

Fresh live run `f2baf436-8602-4e96-ab58-a0a85e9615e0` completed through the production API with Codex Server and `gpt-6-luna` for both builder and fresh verifier. Builder submitted on its first attempt; staged close was sent to the exact turn and both model processes exited. Auto-verification passed. Canonical verification report grades R-01 A, with outcome passed. Final blockers are empty; active and suspended leases are zero. The final worktree is clean and commit `9e074009f36021eb9e0eaeaa4db8c410ff0c0860` contains exactly `FRESH_RUN_OK` plus one newline. Its tree `b3bd65c4f89820dab8327594399917051130819f` matches both accepted runner finalization receipts. Evidence: `/private/tmp/luna-final-proof.json`, `luna-final-events.json`, `luna-final-current.json`, `luna-final-blockers.json`, and `luna-final-digest.json`.

The two failed smoke runs were cancelled through the lifecycle queue, then deleted normally: both DELETE 204, both readback 404. Their diagnostic evidence remains in `/private/tmp`. Total failed runs removed is now 190; the successful run remains visible.

Final full `make test` passed: 6,244 backend tests, five skips; 81 graph qualification tests (eight timing plus 73 others); 502 UI tests across 64 files, UI lint and TypeScript checks. Whole-project Pyright reports zero errors, touched-file Ruff and all permanent boundary checkers pass. All 22 modified source/test files are byte-identical between the tested managed worktree and running main checkout. Final backend remains in normal mode, healthy, and its latest log has no exception traces or ERROR lines.

Scope of proof: the live smoke verifies builder/submission/check/verifier/finalization with the requested model; it is not blanket proof for every routine or model behavior. Usage telemetry is absent for these two model executions (the evidence digest correctly marks graph facts partial); aggregate token/cost display and the digest's stale start-signal summary are outside this cleanup/execution acceptance. Canonical lifecycle and graph events establish completion.
