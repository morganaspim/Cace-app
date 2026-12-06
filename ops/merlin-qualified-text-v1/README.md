# Qualified local text relay repair

This revision restores the existing private Production Merlin text-chat route only when the relay freshly verifies the pinned Qwen GGUF, pinned llama.cpp binary, loopback endpoint, process identity, Studio limits and existing service resource caps. The Site checks the authenticated receipt again before queuing a model request. Neither the model nor Studio is replaced or restarted by this installer.

Model identity and Apache-2.0 license are tied to the official Qwen repository at f86cb2c1fa58255f8052cc32aeede1b7482d4361. Runtime MIT licensing is tied to llama.cpp source 2a4daf0e08d6a9b6993ee0d4a9a3cfc35a6f405c through the original successful OCI build artifact and fresh matching binary hash. This is recorded-build provenance, not a reproducible rebuild or model-capability benchmark.

The deployment runs on the existing cace-oci-a1 runner. It verifies the old relay hash, creates a new root-owned qualification wrapper revision, performs a read-only qualification probe as the existing merlin-studio user, and activates a single new relay service drop-in. Activation checks the actual running relay command. Failure after activation restores and verifies the old relay. Studio/model process identities must remain unchanged. Existing pairing credentials, Site access, model weights, resource settings, and unrelated services are preserved.

The existing browser_relay.py, its User-Agent transport, original merlin_bridge module, Titan virtual environment, working directory and environment remain in use. The wrapper decorates only Studio.status and Studio.start_chat. Exact original source hashes are checked before import.

The matching Site source revision is 1eac4f6151fdbdd381d5e5f3699deed626676ff3. Publication and an end-to-end local-model reply must be recorded separately before claiming recovery complete.

## Work completion policy

Product readiness and agreed acceptance checks determine completion. There is no arbitrary whole-project wall-clock deadline. Save checkpoints and resume across stages or sessions. A bounded request or deployment recovery timeout releases stalled resources; it does not mean the product is abandoned. External paid API budget remains zero. Titan remains unverified; use only public/synthetic or explicitly approved nonsensitive inputs.

## Rollback

The new override is /etc/systemd/system/merlin-production-relay.service.d/qualified-text-v1.conf. The original relay release is retained. A scoped rollback removes only this known override, reloads systemd, restarts only merlin-production-relay.service, and verifies its command points back to the recorded original bridge. A separate Site rollback restores the previous reviewed Site source/deployment. Do not rerun an older full Studio deployment script.
