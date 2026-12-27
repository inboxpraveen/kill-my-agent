"""Named moments in a run where the worker can be killed, in the order they happen."""

CHECKPOINTS = {
    "claimed": "It has just picked up the run",
    "before_model": "Tokens are reserved, the model hasn't been asked",
    "after_model": "The model has answered, the answer isn't saved",
    "before_intent": "The model wants a refund, nothing is in the ledger",
    "before_payment": "The intent is saved, the provider hasn't been called",
    "during_payment": "The payment request is sent, no answer yet",
    "after_payment": "The provider has answered, the result isn't saved",
    "after_save": "The result is saved, the worker is about to move on",
}

# Not a moment to attack. The worker reports that somebody else has the run now.
DROPPED = "dropped"
