"""A deliberately broken worker, to prove that the kills hurt and the referee notices."""

import secrets

from agent.worker import Worker
from chaos.child import main


class CarelessWorker(Worker):
    def _look_up(self, lease, refund, provider):
        return None  # assume it was never paid

    def _send(self, lease, refund, provider):
        return super()._send(lease, {**refund, "idempotency_key": secrets.token_hex(8)}, provider)


if __name__ == "__main__":
    main(CarelessWorker)
