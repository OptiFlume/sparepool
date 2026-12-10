"""Most tests are about something other than the sandbox, and run their pieces directly on this machine.

So the rule about that is switched off for them here, in one place. test_sandbox.py checks the real rule
(REAL_MAY_RUN_DIRECTLY), and the command tests in test_door.py run real processes, which keep it.
"""
from sparepool import policy

REAL_MAY_RUN_DIRECTLY = policy.may_run_directly
policy.may_run_directly = lambda piece, offer, machine: True
REAL_SAYS_WHERE = policy.says_where
policy.says_where = lambda piece: True                 # and so is the rule that each piece says where it may run
