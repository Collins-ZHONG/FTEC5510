"""Read chain evidence and prepare durable settlement transactions."""

from dataclasses import dataclass

from eth_account import Account
from eth_utils import is_same_address
from web3 import EthereumTesterProvider, HTTPProvider, Web3
from web3.exceptions import TransactionNotFound
from web3.logs import DISCARD


class ChainEvidenceError(Exception):
    """The observed chain state does not match a recorded settlement window."""


@dataclass(frozen=True)
class ChainObservation:
    status: str
    tx_hash: str | None = None
    receipt: dict | None = None
    detail: str = ""


class WindowChainClient:
    def __init__(self, web3: Web3, contract, gateway_account,
                 *, finality_blocks: int = 0):
        if finality_blocks < 0:
            raise ValueError('finality_blocks cannot be negative')
        self.web3 = web3
        self.contract = contract
        self.gateway = gateway_account
        self.finality_blocks = finality_blocks

    @classmethod
    def from_rpc(cls, url: str, contract_address: str, abi: list,
                 gateway_key: str | bytes, *, finality_blocks: int = 0):
        web3 = Web3(HTTPProvider(url))
        if not web3.is_connected():
            raise ConnectionError('Cannot reach settlement RPC')
        return cls(web3, web3.eth.contract(address=contract_address, abi=abi),
                   Account.from_key(gateway_key), finality_blocks=finality_blocks)

    @staticmethod
    def _ids(window: dict) -> tuple[bytes, bytes]:
        return (Web3.keccak(text=window['mandate_id']),
                Web3.keccak(text=window['window_id']))

    def _expected(self, window: dict) -> tuple[list[str], list[int]]:
        groups = sorted(window['groups'], key=lambda group: group['event_index'])
        return ([Web3.to_checksum_address(group['payee']) for group in groups],
                [group['amount'] for group in groups])

    def _check_identity(self, window: dict, attempt: dict | None = None) -> None:
        if attempt is not None and (
                attempt['chain_id'] != self.web3.eth.chain_id
                or not is_same_address(attempt['contract_address'], self.contract.address)
                or not is_same_address(attempt['gateway_address'], self.gateway.address)):
            raise ChainEvidenceError('Transaction chain, contract or Gateway mismatch')
        session_id, _ = self._ids(window)
        session = self.contract.functions.sessions(session_id).call()
        if (not is_same_address(session[0], window['owner'])
                or not is_same_address(session[1], self.gateway.address)
                or session[2] != window['session_cap']):
            raise ChainEvidenceError('Contract session does not match the mandate')

    def can_pay(self, window: dict) -> bool:
        self._check_identity(window)
        session_id, _ = self._ids(window)
        session = self.contract.functions.sessions(session_id).call()
        return (session[3] + window['total_amount'] <= session[2]
                and self.contract.functions.balances(session[0]).call()
                >= window['total_amount'])

    def prepare(self, window: dict, *, gas_limit: int = 1_000_000) -> dict:
        self._check_identity(window)
        session_id, batch_id = self._ids(window)
        payees, amounts = self._expected(window)
        nonce = self.web3.eth.get_transaction_count(self.gateway.address, 'pending')
        tx = self.contract.functions.settleBatch(
            session_id, batch_id, payees, amounts).build_transaction({
                'from': self.gateway.address, 'nonce': nonce,
                'gas': gas_limit, 'gasPrice': self.web3.eth.gas_price,
                'chainId': self.web3.eth.chain_id,
            })
        signed = self.gateway.sign_transaction(tx)
        return {'tx_hash': Web3.to_hex(signed.hash),
                'raw_tx': Web3.to_hex(signed.raw_transaction),
                'chain_id': self.web3.eth.chain_id,
                'contract_address': self.contract.address,
                'gateway_address': self.gateway.address, 'nonce': nonce}

    def broadcast(self, attempt: dict) -> str:
        raw = bytes.fromhex(attempt['raw_tx'][2:])
        actual = Web3.to_hex(self.web3.eth.send_raw_transaction(raw))
        if actual.lower() != attempt['tx_hash'].lower():
            raise ChainEvidenceError('Broadcast returned a different transaction hash')
        return actual

    def _verified_receipt(self, window: dict, tx_hash: str) -> ChainObservation:
        raw = self.web3.eth.get_transaction_receipt(tx_hash)
        if raw.status != 1:
            return ChainObservation('failed', tx_hash, detail='Transaction reverted')
        if self.web3.eth.block_number - raw.blockNumber < self.finality_blocks:
            return ChainObservation('pending', tx_hash, detail='Waiting for confirmations')
        tx = self.web3.eth.get_transaction(tx_hash)
        if (not is_same_address(tx['from'], self.gateway.address)
                or not is_same_address(tx['to'], self.contract.address)):
            raise ChainEvidenceError('Settlement transaction sender or target mismatch')
        function, args = self.contract.decode_function_input(tx['input'])
        session_id, batch_id = self._ids(window)
        payees, amounts = self._expected(window)
        if (function.fn_name != 'settleBatch'
                or bytes(args['sessionId']) != session_id
                or bytes(args['batchId']) != batch_id
                or [address.lower() for address in args['payees']]
                != [address.lower() for address in payees]
                or list(args['amounts']) != amounts):
            raise ChainEvidenceError('Settlement calldata differs from the window')
        batch_events = self.contract.events.BatchSettled().process_receipt(raw, errors=DISCARD)
        payment_events = self.contract.events.PaymentSettled().process_receipt(raw, errors=DISCARD)
        if (len(batch_events) != 1 or len(payment_events) != len(payees)
                or batch_events[0]['args']['sessionId'] != session_id
                or batch_events[0]['args']['batchId'] != batch_id
                or batch_events[0]['args']['total'] != window['total_amount']
                or batch_events[0]['args']['count'] != len(payees)):
            raise ChainEvidenceError('Missing or conflicting settlement events')
        payments = []
        for index, event in enumerate(payment_events):
            values = event['args']
            if (values['sessionId'] != session_id or values['batchId'] != batch_id
                    or not is_same_address(values['payee'], payees[index])
                    or values['amount'] != amounts[index]):
                raise ChainEvidenceError('Payment event differs from the window')
            payments.append({'payee': values['payee'], 'amount': values['amount']})
        return ChainObservation('confirmed', tx_hash, {
            'status': 1, 'transaction_hash': tx_hash,
            'session_id': Web3.to_hex(session_id), 'batch_id': Web3.to_hex(batch_id),
            'total': window['total_amount'], 'payments': payments,
            'block_number': raw.blockNumber,
        })

    def inspect(self, window: dict, attempt: dict | None = None) -> ChainObservation:
        self._check_identity(window, attempt)
        session_id, batch_id = self._ids(window)
        processed = self.contract.functions.processedBatches(session_id, batch_id).call()
        if processed:
            topic0 = Web3.keccak(text='BatchSettled(bytes32,bytes32,uint256,uint256)')
            query = {'fromBlock': 0, 'toBlock': 'latest'}
            if not isinstance(self.web3.provider, EthereumTesterProvider):
                query.update({'address': self.contract.address,
                              'topics': [topic0, session_id, batch_id]})
            # EthereumTesterProvider ignores combined log filters; filter its small local log set.
            logs = [log for log in self.web3.eth.get_logs(query) if (
                    is_same_address(log['address'], self.contract.address)
                    and len(log['topics']) == 3
                    and bytes(log['topics'][0]) == topic0
                    and bytes(log['topics'][1]) == session_id
                    and bytes(log['topics'][2]) == batch_id)]
            if len(logs) != 1:
                raise ChainEvidenceError('Processed batch lacks one unique settlement event')
            found_hash = Web3.to_hex(logs[0]['transactionHash'])
            if attempt is not None and attempt['tx_hash'].lower() != found_hash.lower():
                raise ChainEvidenceError('Processed batch differs from recorded attempt')
            return self._verified_receipt(window, found_hash)
        if attempt is None:
            return ChainObservation('absent')
        try:
            receipt = self.web3.eth.get_transaction_receipt(attempt['tx_hash'])
        except TransactionNotFound:
            try:
                self.web3.eth.get_transaction(attempt['tx_hash'])
            except TransactionNotFound:
                return ChainObservation('missing', attempt['tx_hash'])
            return ChainObservation('pending', attempt['tx_hash'])
        if receipt.status == 0:
            return ChainObservation('failed', attempt['tx_hash'], detail='Transaction reverted')
        raise ChainEvidenceError('Successful transaction lacks processed batch state')
