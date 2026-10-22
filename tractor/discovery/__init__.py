# tractor: structured concurrent "actors".
# Copyright 2018-eternity Tyler Goodlet.

# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.

# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.

# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

'''
Actor discovery and registrar implementation package.

Network declarations and helpers are public from `tractor.net`.

'''
from ._backend import (
    ActorRecord as ActorRecord,
    DiscoveryConfig as DiscoveryConfig,
    DiscoveryIdentityError as DiscoveryIdentityError,
    DiscoverySession as DiscoverySession,
    DiscoverySnapshot as DiscoverySnapshot,
    NoReachableEndpoint as NoReachableEndpoint,
    open_discovery as open_discovery,
)
