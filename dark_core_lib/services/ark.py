"""ARK service for read and write operations."""

from datetime import datetime, timezone
from typing import Optional, Sequence

from dark_core_lib.exceptions import (
    ReadOnlyModeError,
    ARKError,
    ARKNotFoundError,
)
from dark_core_lib.models import ARKInfo, ARKPublishOperation, ARKPublishResult
from dark_core_lib.services.tx import _get_signed_raw_tx, send_contract_tx


class ARKService:
    """Manage dARK contract ARK operations."""

    def __init__(self, w3, contract, config, authority_service=None):
        self.w3 = w3
        self.contract = contract
        self.config = config
        self.authority_service = authority_service

    def _ensure_write_mode(self) -> None:
        if self.config.read_only:
            raise ReadOnlyModeError("This operation requires write mode")
        if self.authority_service is None:
            raise ReadOnlyModeError("Authority service is not configured")

    def _account_for_authority(self, uuid: str):
        """Return the signing account for an authority UUID."""
        _, private_key = self.authority_service.get_signing_credentials(uuid)
        return self.w3.eth.account.from_key(private_key)

    def resolve(self, naan: str, name: str) -> str:
        """Resolve ARK identifier to URL."""
        try:
            return self.contract.functions.resolve(naan, name).call()
        except Exception as exc:
            if "ARK not found" in str(exc):
                raise ARKNotFoundError(f"ARK not found: ark:{naan}/{name}") from exc
            raise ARKError(f"Failed to resolve ARK: {exc}") from exc

    def exists(self, naan: str, name: str) -> bool:
        """Check if an ARK exists."""
        return self.contract.functions.ark_exists(naan, name).call()

    def get(self, naan: str, name: str) -> ARKInfo:
        """Get full ARK metadata."""
        try:
            result = self.contract.functions.get_ark(naan, name).call()
            ark_name, ark_naan, url, cid, owner, created_at, updated_at = result
            return ARKInfo(
                naan=ark_naan,
                name=ark_name,
                url=url,
                cid=cid,
                owner=owner,
                created_at=datetime.fromtimestamp(created_at, tz=timezone.utc),
                updated_at=datetime.fromtimestamp(updated_at, tz=timezone.utc),
            )
        except Exception as exc:
            if "ARK not found" in str(exc):
                raise ARKNotFoundError(f"ARK not found: ark:{naan}/{name}") from exc
            raise ARKError(f"Failed to get ARK: {exc}") from exc

    def owned_count(self, wallet: str) -> int:
        """New contracts maintain a counter; legacy contracts are checked by events.

        Every creation is read at the same block. This fallback supports retirement
        checks on existing immutable contracts without assuming local DB coverage.
        """
        block = self.w3.eth.block_number
        try:
            count_function = self.contract.functions.get_owned_ark_count(wallet)
        except Exception:
            count_function = None
        if count_function is not None:
            # Empty-return decoding is the only supported legacy fallback. RPC errors
            # must propagate: an unavailable count is not a count of zero.
            from web3.exceptions import BadFunctionCallOutput, ContractLogicError
            try:
                return int(count_function.call(block_identifier=block))
            except BadFunctionCallOutput:
                pass
            except ContractLogicError as exc:
                # Solidity contracts with no fallback revert unknown selectors
                # with empty data. Do not swallow RPC failures or reasoned reverts.
                if getattr(exc, "data", None) not in ("0x", b""):
                    raise
        count = 0
        for start in range(0, block + 1, 2000):
            logs = self.contract.events.ARKCreated().get_logs(from_block=start, to_block=min(start + 1999, block))
            for event in logs:
                args = event['args']
                record = self.contract.functions.get_ark(args['naan'], args['name']).call(block_identifier=block)
                if record[4].lower() == wallet.lower():
                    count += 1
        return count

    def owned_records(self, wallet: str, offset: int = 0, limit: int = 50):
        """Fold creation/transfer events at one block, then verify page owners.

        This indexes blockchain records, never a Minter's lifecycle database.
        Events from the immutable migration preserve original owner information.
        """
        block = self.w3.eth.block_number
        owners = {}
        for start in range(0, block + 1, 2000):
            end = min(start + 1999, block)
            events = list(self.contract.events.ARKCreated().get_logs(from_block=start, to_block=end))
            events += list(self.contract.events.ARKOwnershipTransferred().get_logs(from_block=start, to_block=end))
            for event in sorted(events, key=lambda e: (e['blockNumber'], e['logIndex'])):
                args = event['args']
                owners[(args['naan'], args['name'])] = args.get('new_owner', args.get('owner'))
        identifiers = sorted(k for k, owner in owners.items() if owner.lower() == wallet.lower())
        # The count getter is available on the ownership-enabled contract.
        count = int(self.contract.functions.get_owned_ark_count(wallet).call(block_identifier=block))
        if len(identifiers) != count:
            raise ARKError('Blockchain ownership event inventory is incomplete')
        records = []
        for naan, name in identifiers[offset:offset+limit]:
            value = self.contract.functions.get_ark(naan, name).call(block_identifier=block)
            if value[4].lower() != wallet.lower():
                raise ARKError('Blockchain ownership event inventory disagrees with registry')
            records.append({'naan': naan, 'name': name, 'ark': f'ark:{naan}/{name}',
                'owner': value[4], 'url': value[2], 'cid': value[3], 'transferable': True})
        return records, count

    def transfer_owner(self, naan: str, name: str, expected_owner: str, new_owner: str):
        self._ensure_write_mode()
        if self.authority_service.admin_account is None:
            raise ReadOnlyModeError("Admin signer is required")
        return send_contract_tx(self.w3,
            self.contract.functions.transfer_ark_owner(naan, name, expected_owner, new_owner),
            self.authority_service.admin_account, self.config.default_gas_limit,
            self.config.tx_timeout_seconds)

    def create(
        self,
        uuid: str,
        naan: str,
        name: str,
        url: str,
        cid: str,
        fetch_result: bool = True,
    ) -> Optional[ARKInfo]:
        """Create a new ARK owned by an authority UUID."""
        self._ensure_write_mode()

        account = self._account_for_authority(uuid)

        send_contract_tx(
            self.w3,
            self.contract.functions.create_ark(naan, name, url, cid),
            account,
            gas_limit=self.config.default_gas_limit,
            timeout_seconds=self.config.tx_timeout_seconds,
        )

        if fetch_result:
            return self.get(naan, name)
        return None

    def update(
        self,
        uuid: str,
        naan: str,
        name: str,
        url: str,
        cid: str,
        fetch_result: bool = True,
    ) -> Optional[ARKInfo]:
        """Update an existing ARK using authority UUID credentials."""
        self._ensure_write_mode()

        account = self._account_for_authority(uuid)

        send_contract_tx(
            self.w3,
            self.contract.functions.update_ark(naan, name, url, cid),
            account,
            gas_limit=self.config.default_gas_limit,
            timeout_seconds=self.config.tx_timeout_seconds,
        )

        if fetch_result:
            return self.get(naan, name)
        return None

    def estimate_operation_gas(self, uuid: str, operation: ARKPublishOperation) -> int:
        """Estimate gas for one semantic ARK write operation."""
        self._ensure_write_mode()
        account = self._account_for_authority(uuid)
        contract_func = self._contract_func_for_operation(operation)
        return int(contract_func.estimate_gas({"from": account.address}))

    def publish_operation(
        self,
        uuid: str,
        operation: ARKPublishOperation,
        gas_limit: int,
        gas_estimate: Optional[int] = None,
    ) -> ARKPublishResult:
        """Publish one ARK operation with an explicit gas limit."""
        self._ensure_write_mode()
        if gas_limit <= 0:
            raise ValueError("gas_limit must be > 0")

        account = self._account_for_authority(uuid)
        try:
            contract_func = self._contract_func_for_operation(operation)
            tx_payload = {
                "from": account.address,
                "nonce": self.w3.eth.get_transaction_count(account.address, "pending"),
                "gas": gas_limit,
                "gasPrice": self.w3.eth.gas_price,
            }
            chain_id = getattr(self.config, "chain_id", None)
            if chain_id is not None:
                tx_payload["chainId"] = chain_id

            tx = contract_func.build_transaction(tx_payload)
            signed = self.w3.eth.account.sign_transaction(tx, account.key)
            tx_hash = self.w3.eth.send_raw_transaction(_get_signed_raw_tx(signed))
        except Exception as exc:
            return ARKPublishResult(
                ref=operation.ref,
                action=operation.action,
                status="send_failed",
                error=f"Failed to send transaction: {exc}",
                gas_limit=gas_limit,
                gas_estimate=gas_estimate,
            )

        try:
            receipt = self.w3.eth.wait_for_transaction_receipt(
                tx_hash,
                timeout=self.config.tx_timeout_seconds,
            )
        except Exception as exc:
            return ARKPublishResult(
                ref=operation.ref,
                action=operation.action,
                status="ambiguous",
                error=f"Failed waiting for receipt: {exc}",
                gas_limit=gas_limit,
                gas_estimate=gas_estimate,
            )

        status = receipt.get("status", 0)
        if status == 1:
            return ARKPublishResult(
                ref=operation.ref,
                action=operation.action,
                status="confirmed",
                gas_limit=gas_limit,
                gas_used=receipt.get("gasUsed"),
                gas_estimate=gas_estimate,
            )

        return ARKPublishResult(
            ref=operation.ref,
            action=operation.action,
            status="reverted",
            error="Transaction reverted",
            gas_limit=gas_limit,
            gas_used=receipt.get("gasUsed"),
            gas_estimate=gas_estimate,
        )

    def publish_operations(
        self,
        uuid: str,
        operations: Sequence[ARKPublishOperation],
        pipeline_size: int = 20,
    ) -> list[ARKPublishResult]:
        """Publish ARK create/update operations with sequential nonce pipelining."""
        self._ensure_write_mode()
        if pipeline_size <= 0:
            raise ValueError("pipeline_size must be > 0")
        if not operations:
            return []

        account = self._account_for_authority(uuid)
        nonce = self.w3.eth.get_transaction_count(account.address, "pending")

        results: list[ARKPublishResult] = []
        stop_pipeline = False

        for start in range(0, len(operations), pipeline_size):
            window = list(operations[start : start + pipeline_size])
            if stop_pipeline:
                results.extend(
                    ARKPublishResult(
                        ref=operation.ref,
                        action=operation.action,
                        status="not_sent",
                        error="Skipped after an earlier pipeline uncertainty",
                    )
                    for operation in window
                )
                continue

            signed_items = []
            window_gas_price = None
            for operation in window:
                try:
                    contract_func = self._contract_func_for_operation(operation)
                    # All transactions in this window are signed before any are sent.
                    if window_gas_price is None:
                        window_gas_price = self.w3.eth.gas_price
                    tx_payload = {
                        "from": account.address,
                        "nonce": nonce,
                        "gas": self.config.default_gas_limit,
                        "gasPrice": window_gas_price,
                    }
                    chain_id = getattr(self.config, "chain_id", None)
                    if chain_id is not None:
                        tx_payload["chainId"] = chain_id

                    tx = contract_func.build_transaction(tx_payload)
                    signed = self.w3.eth.account.sign_transaction(tx, account.key)
                    signed_items.append((operation, signed))
                    nonce += 1
                except Exception as exc:
                    for signed_operation, _ in signed_items:
                        results.append(
                            ARKPublishResult(
                                ref=signed_operation.ref,
                                action=signed_operation.action,
                                status="not_sent",
                                error="Skipped because window build/sign failed before send",
                            )
                        )
                    results.append(
                        ARKPublishResult(
                            ref=operation.ref,
                            action=operation.action,
                            status="send_failed",
                            error=f"Failed to build/sign transaction: {exc}",
                        )
                    )
                    self._append_not_sent(results, window, operation)
                    stop_pipeline = True
                    break

            if stop_pipeline:
                continue

            sent_items = []
            send_failure = None
            for index, (operation, signed) in enumerate(signed_items):
                try:
                    tx_hash = self.w3.eth.send_raw_transaction(_get_signed_raw_tx(signed))
                    sent_items.append((operation, tx_hash))
                except Exception as exc:
                    send_failure = (index, operation, exc)
                    stop_pipeline = True
                    break

            receipt_failed = False
            for index, (operation, tx_hash) in enumerate(sent_items):
                if receipt_failed:
                    results.append(
                        ARKPublishResult(
                            ref=operation.ref,
                            action=operation.action,
                            status="ambiguous",
                            error="Receipt not checked after earlier receipt uncertainty",
                        )
                    )
                    continue

                try:
                    receipt = self.w3.eth.wait_for_transaction_receipt(
                        tx_hash,
                        timeout=self.config.tx_timeout_seconds,
                    )
                except Exception as exc:
                    results.append(
                        ARKPublishResult(
                            ref=operation.ref,
                            action=operation.action,
                            status="ambiguous",
                            error=f"Failed waiting for receipt: {exc}",
                        )
                    )
                    receipt_failed = True
                    stop_pipeline = True
                    continue

                status = receipt.get("status", 0)
                if status == 1:
                    results.append(
                        ARKPublishResult(
                            ref=operation.ref,
                            action=operation.action,
                            status="confirmed",
                        )
                    )
                else:
                    results.append(
                        ARKPublishResult(
                            ref=operation.ref,
                            action=operation.action,
                            status="reverted",
                            error="Transaction reverted",
                        )
                    )

            if send_failure is not None:
                failed_index, failed_operation, exc = send_failure
                results.append(
                    ARKPublishResult(
                        ref=failed_operation.ref,
                        action=failed_operation.action,
                        status="send_failed",
                        error=f"Failed to send transaction: {exc}",
                    )
                )
                for not_sent_operation, _ in signed_items[failed_index + 1 :]:
                    results.append(
                        ARKPublishResult(
                            ref=not_sent_operation.ref,
                            action=not_sent_operation.action,
                            status="not_sent",
                            error="Skipped to avoid a nonce gap after send failure",
                        )
                    )

        return results

    def _contract_func_for_operation(self, operation: ARKPublishOperation):
        """Return the contract function for a semantic ARK operation."""
        if operation.action == "create":
            return self.contract.functions.create_ark(
                operation.naan,
                operation.name,
                operation.url,
                operation.cid,
            )
        if operation.action == "update":
            return self.contract.functions.update_ark(
                operation.naan,
                operation.name,
                operation.url,
                operation.cid,
            )
        raise ValueError(f"Unsupported ARK publish action: {operation.action}")

    def _append_not_sent(
        self,
        results: list[ARKPublishResult],
        window: list[ARKPublishOperation],
        failed_operation: ARKPublishOperation,
    ) -> None:
        """Mark remaining operations in a window as not sent after an early failure."""
        failed_seen = False
        for operation in window:
            if operation is failed_operation:
                failed_seen = True
                continue
            if failed_seen:
                results.append(
                    ARKPublishResult(
                        ref=operation.ref,
                        action=operation.action,
                        status="not_sent",
                        error="Skipped after an earlier pipeline failure",
                    )
                )

    def get_count(self) -> int:
        """Get the total number of ARKs registered on the blockchain."""
        return self.contract.functions.get_ark_count().call()

    #: Block window get_recent scans at a time, walking back from the tip.
    #: Deliberately small and fixed: an ARKCreated burst can pack thousands of
    #: events into a few hundred blocks, and the first non-empty window is
    #: fully decoded. Empty windows are cheap, so a small window is affordable
    #: even when recent blocks hold no ARKs.
    _RECENT_WINDOW = 512
    #: Stop scanning ARKCreated logs after this many blocks back from the tip.
    #: Older ARKs simply do not appear in the "recent" view.
    _RECENT_MAX_LOOKBACK_BLOCKS = 100_000

    def get_recent(
        self,
        limit: int = 10,
        max_lookback_blocks: Optional[int] = None,
    ) -> list[dict]:
        """Get the most recent ARKs registered on the blockchain.

        Walks ``ARKCreated`` logs backwards from the chain tip one block
        window at a time, stopping as soon as ``limit`` events are collected
        or ``max_lookback_blocks`` have been scanned. When no ARKs exist the
        on-chain counter short-circuits the scan entirely.
        """
        import logging

        if self.get_count() == 0:
            return []

        if max_lookback_blocks is None:
            max_lookback_blocks = self._RECENT_MAX_LOOKBACK_BLOCKS

        latest_block = self.w3.eth.block_number
        oldest_block = max(0, latest_block - max_lookback_blocks)

        events: list = []
        current_to_block = latest_block

        while current_to_block > oldest_block and len(events) < limit:
            span = self._RECENT_WINDOW
            while True:
                current_from_block = max(oldest_block, current_to_block - span + 1)
                try:
                    chunk_events = self.contract.events.ARKCreated.get_logs(
                        from_block=current_from_block,
                        to_block=current_to_block,
                    )
                    break
                except Exception as exc:
                    if span > 64:
                        span //= 2
                        continue
                    logging.error(
                        "get_recent: giving up on blocks %s-%s: %s",
                        current_from_block,
                        current_to_block,
                        exc,
                    )
                    return self._format_recent_events(events, limit)

            events = list(chunk_events) + events
            current_to_block = current_from_block - 1

        return self._format_recent_events(events, limit)

    @staticmethod
    def _format_recent_events(events: list, limit: int) -> list[dict]:
        """Map raw ARKCreated events to newest-first ARK dictionaries."""
        recent_events = events[-limit:] if events else []
        result = []
        for event in recent_events:
            args = event.get("args", {})
            result.append({
                "pid": f"ark:{args.get('naan')}/{args.get('name')}",
                "naan": args.get("naan"),
                "name": args.get("name"),
                "owner": args.get("owner"),
                "url": args.get("url"),
                "cid": args.get("cid"),
            })
        return result[::-1]
