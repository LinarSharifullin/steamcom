import copy
import re
import struct
from typing import List
import urllib.parse as urlparse
from http import HTTPStatus

from requests import Session

from steamcom.models import HistoryStatus
from steamcom.exceptions import LoginRequired, ApiException


def login_required(func):
    def func_wrapper(self, *args, **kwargs):
        if self.was_login_executed is False:
            raise LoginRequired('Use LoginExecutor.login method first')
        else:
            return func(self, *args, **kwargs)
    return func_wrapper


def merge_items_with_descriptions_from_inventory(inventory_response: dict,
                                                 context_id: str) -> dict:
    inventory = inventory_response.get('assets', [])
    if not inventory:
        return {}
    descriptions = {}
    for description in inventory_response['descriptions']:
        descriptions[get_description_key(description)] = description
    return merge_items(inventory, descriptions, context_id=context_id)


def merge_items(items: List[dict], descriptions: dict, **kwargs) -> dict:
    merged_items = {}
    for item in items:
        description_key = get_description_key(item)
        description = copy.copy(descriptions[description_key])
        item_id = item.get('id') or item['assetid']
        description['contextid'] = item.get('contextid')\
            or kwargs['context_id']
        description['id'] = item_id
        description['amount'] = item['amount']
        merged_items[item_id] = description
    return merged_items


def get_description_key(item: dict) -> str:
    return item['classid'] + '_' + item['instanceid']


def parse_price(price_string: str) -> float:
    price_string_without_space = price_string.replace(' ', '')
    price_without_letters = re.sub(r"[^0-9,]", "", price_string_without_space)
    price_with_dot_instead_comma = price_without_letters.replace(',', '.')
    return float(price_with_dot_instead_comma)


def parse_history(history):
    unowned_ids = {}
    for app_id, app_data in history['assets'].items():
        for context_id, context_data in app_data.items():
            for asset, asset_data in context_data.items():
                if 'unowned_id' in asset_data:
                    unowned_ids[asset_data['unowned_id']] = asset
                else:
                    unowned_ids[asset] = asset

    for event in history['events']:
        if event['event_type'] == HistoryStatus.LISTED.value\
                or event['event_type'] == HistoryStatus.CANCELED.value:
            listing = history['listings'][event['listingid']]
            price = listing['original_price'] / 100
            currency_id = listing['currencyid']
            asset_id = listing['asset']['id']
            app_id = str(listing['asset']['appid'])
            context_id = listing['asset']['contextid']
            asset = history['assets'][app_id][context_id][asset_id]
            event.update({'price': price, 'currency_id': currency_id,
                         'asset': asset})
        else:
            purchase_id = event['listingid'] + '_' + event['purchaseid']
            purchase = history['purchases'][purchase_id]
            if event['event_type'] == HistoryStatus.PURCHASED:
                currency_id = purchase['received_currencyid']
                partner_currency_id = purchase['currencyid']
                price = (purchase['paid_amount'] + purchase['paid_fee']) / 100
            else:
                currency_id = purchase['currencyid']
                partner_currency_id = purchase['received_currencyid']
                price = purchase['received_amount'] / 100
            asset_id = purchase['asset']['id']
            app_id = str(purchase['asset']['appid'])
            context_id = purchase['asset']['contextid']
            new_asset_id = purchase['asset']['new_id']
            if 'asset_id' in unowned_ids:
                original_id = unowned_ids[asset_id]
            else:
                listing = history['listings'][event['listingid']]
                original_id = listing['asset']['id']
            asset = history['assets'][app_id][context_id][original_id]
            event.update({
                'price': price,
                'currency_id': currency_id,
                'partner_currency_id': partner_currency_id,
                'new_asset_id': new_asset_id,
                'asset': asset
            })
    return history['events']


def parse_graph(graph: list) -> dict:
    parsed_graph = {}
    for dot in reversed(graph):
        date = dot[0][:11]
        time = dot[0][12:14]
        price = dot[1]
        value = int(dot[2])
        if date not in parsed_graph:
            parsed_graph[date] = {}
        parsed_graph[date][time] = {'price': price,
                                    'sales': value}
    return parsed_graph


def parse_orders_histogram(histogram: dict) -> dict:
    orders = []
    listings = []
    previous_quantity = 0
    for order in histogram['buy_order_graph']:
        price = order[0]
        quantity = order[1] - previous_quantity
        previous_quantity = order[1]
        orders.append({'price': price, 'quantity': quantity})
    previous_quantity = 0
    for listing in histogram['sell_order_graph']:
        price = listing[0]
        quantity = listing[1] - previous_quantity
        previous_quantity = listing[1]
        listings.append({'price': price, 'quantity': quantity})
    parsed_histogram = {
        'buy_order_graph': orders,
        'sell_order_graph': listings
    }
    return parsed_histogram


def api_request(session: Session, url: str, params: dict = None,
                    headers: dict = None, data: dict = None) -> dict:
    default_headers = {}
    if headers:
        default_headers.update(headers)
    if data:
        response = session.post(url, params=params, headers=default_headers,
                                data=data)
    else:
        response = session.get(url, params=params, headers=default_headers)
    if response.status_code != HTTPStatus.OK:
        if response.status_code != HTTPStatus.NOT_ACCEPTABLE and 'createbuyorder' not in url:
            raise ApiException(f'HTTP status code: {response.status_code}')
    if 'application/json' not in response.headers.get('Content-Type', ''):
        raise ApiException('Not returned body')
    response_json = response.json()
    if not response_json:
        raise ApiException('An empty response returned')
    return response_json


def get_key_value_from_url(url: str, key: str, case_sensitive: bool = True)\
        -> str:
    params = urlparse.urlparse(url).query
    if case_sensitive:
        return urlparse.parse_qs(params)[key][0]
    else:
        return CaseInsensitiveDict(urlparse.parse_qs(params))[key][0]


def account_id_to_steam_id(account_id: str) -> str:
    first_bytes = int(account_id).to_bytes(4, byteorder='big')
    last_bytes = 0x1100001.to_bytes(4, byteorder='big')
    return str(struct.unpack('>Q', last_bytes + first_bytes)[0])


def create_offer_dict(my_items: list, them_items: list) -> dict:
    return {
        'newversion': True,
        'version': 4,
        'me': {
            'assets': convert_assets_from_inventory_to_offer_format(my_items),
            'currency': [],
            'ready': False
        },
        'them': {
            'assets': convert_assets_from_inventory_to_offer_format(
                them_items),
            'currency': [],
            'ready': False
        }
    }


def convert_assets_from_inventory_to_offer_format(
        inventory_format: dict) -> dict:
    offer_format = []
    for asset, asset_data in inventory_format.items():
        offer_format.append({
            'appid': asset_data['appid'],
            'contextid': asset_data['contextid'],
            'amount': asset_data['amount'],
            'assetid': asset
        })
    return offer_format
