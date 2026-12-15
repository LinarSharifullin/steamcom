from datetime import datetime
from typing import Union
import requests
import json
import time
import urllib.parse
import re

from steamcom.utils import (login_required, parse_history, api_request)
from steamcom.models import SteamUrl, Result
from steamcom.exceptions import ApiException, SessionIsInvalid
from steamcom.confirmations import ConfirmationExecutor


class SteamMarket:

    def __init__(self, steam_id: str = '', currency_id: int = None,
                 confirmations: ConfirmationExecutor = None,
                 session: requests.Session = requests.Session()) -> None:
        self.steam_id = steam_id
        self.currency_id = currency_id
        self.session = session
        self.was_login_executed = False
        self.confirmations = confirmations

    @login_required
    def get_price_history(self, app_id: str, market_hash_name: str) -> dict:
        pricehistory_url = f'{SteamUrl.COMMUNITY}/market/actions'
        params = {
            'q': 'QueryPriceHistory',
            'qp': json.dumps([int(app_id), market_hash_name])
        }
        pricehistory_response = api_request(self.session, pricehistory_url, params)
        if not pricehistory_response['data']:
            text = f'Problem getting price history for {market_hash_name}: {pricehistory_response}'
            raise ApiException(text)
        parsed_graph = {}
        for dot in reversed(pricehistory_response['data']['prices']):
            dot_datetime = datetime.fromtimestamp(dot['time'])
            date = dot_datetime.strftime('%b %d %Y')
            time = dot_datetime.strftime('%H')
            if date not in parsed_graph:
                parsed_graph[date] = {}
            price = round(dot['price_median'], 3)
            parsed_graph[date][time] = {'price': price, 'sales': dot['purchases']}
        return parsed_graph

    def get_orders_histogram(self, app_id: str, market_hash_name: str) -> dict:
        orderbook_url = f'{SteamUrl.COMMUNITY}/market/orderbook'
        params = {
            'q': 'Load',
            'qp': json.dumps([int(app_id), market_hash_name])
        }
        orderbook_response = api_request(self.session, orderbook_url, params)
        if not orderbook_response['data']['success']:
            raise ApiException(f'Histogram for {market_hash_name} not received: {orderbook_response}')
        orderbook = orderbook_response['data']['data']
        if not orderbook['rgCompactBuyOrders']\
                or not orderbook['rgCompactSellOrders']:
            raise ApiException('Buy or sell order graph not in body')
        histogram = dict()
        histogram['buy_order_graph'] = [
            {
                "price": orderbook['rgCompactBuyOrders'][i]/100,
                "quantity": orderbook['rgCompactBuyOrders'][i + 1]
            }
            for i in range(0, len(orderbook['rgCompactBuyOrders']) - 1, 2)
        ]
        histogram['sell_order_graph'] = [
            {
                "price": orderbook['rgCompactSellOrders'][i]/100,
                "quantity": orderbook['rgCompactSellOrders'][i + 1]
            }
            for i in range(0, len(orderbook['rgCompactSellOrders']) - 1, 2)
        ]
        return histogram

    def get_my_listings(self, limit:int =100, delay:int = 3) -> dict:
        listings_url = f'{SteamUrl.COMMUNITY}/market/actions'
        pending_params = {
            'q': 'QueryMyListings',
            'qp': json.dumps([0, limit, {'category': 'pendingconfirmation', 'bGetAllData':True}])
        }
        headers = {
            'Referer': f'{SteamUrl.COMMUNITY}/market/'
        }
        listings_pendings = api_request(self.session, listings_url, pending_params, headers)['data']
        my_listings = self._extract_listings(listings_pendings['rgItems'], True)
        print(f'{listings_pendings["cTotal"]} pending listings received')
        all_listings_received = False
        offset = 0
        while not all_listings_received:
            time.sleep(delay)
            active_params = {
                'q': 'QueryMyListings',
                'qp': json.dumps([offset, limit, {'category': 'active', 'bGetAllData':True}])
            }
            listings_active = api_request(self.session, listings_url, active_params, headers)['data']
            my_listings.update(self._extract_listings(listings_active['rgItems'], False))
            offset += 100
            print(f'{min(listings_active["cTotal"], offset)}/{listings_active["cTotal"]} listings received')
            if listings_active['cTotal'] < offset:
                all_listings_received = True
        return my_listings

    def _extract_listings(self, listings: dict, need_confirmation: bool) -> dict:
        extracted_listings = {}
        for listing in listings:
            extracted_listings[listing['listing']['listingid']] = {
                'listing_id': listing['listing']['listingid'],
                'your_receive': int(listing['listing']['price'])/100,
                'buyer_pay': (int(listing['listing']['price']) + int(listing['listing']['fee']))/100,
                'created_timestamp': listing['listing']['time_created'],
                'need_confirmation': need_confirmation,
                'description': listing['description']
            }
            extracted_listings[listing['listing']['listingid']]['description'].update({
                'amount': listing['listing']['asset']['amount'],
                'contextid': listing['listing']['asset']['contextid'],
                'id': listing['listing']['asset']['id'],
                'original_amount': listing['listing']['asset']['original_amount'],
                'status': listing['listing']['asset']['status']
            })
        return extracted_listings

    @login_required
    def get_my_market_listings(self, delay: int = 3) -> dict:
        """"
        Steam has updated the main marketplace page, this method no longer works
        Use `get_my_listings` instead.
        """
        raise Exception('This function no longer works, use get_my_listings instead.')

    def get_my_orders(self, limit:int =100, delay:int = 3) -> list:
        url = f'{SteamUrl.COMMUNITY}/market/actions'
        headers = {
            'Referer': f'{SteamUrl.COMMUNITY}/market/'
        }
        my_orders = []
        all_orders_received = False
        offset = 0
        while not all_orders_received:
            time.sleep(delay)
            params = {
                'q': 'QueryMyBuyOrders',
                'qp': json.dumps([offset, limit, True])
            }
            orders = api_request(self.session, url, params, headers)['data']
            my_orders.extend(order['order'] for order in orders['rgItems'])
            offset += 100
            print(f'{min(orders["cTotal"], offset)}/{orders["cTotal"]} orders received')
            if orders['cTotal'] < offset:
                all_orders_received = True
        return my_orders

    @login_required
    def create_buy_order(self, app_id: str, market_hash_name: str,
                         price_single_item: str, quantity: int,
                         confirm: bool = True) -> dict:
        if confirm and not self.confirmations.identity_secret:
                raise ValueError('Cannot be confirmed without identity_secret')
        data = {
            'm': 'CreateBuyOrder',
            'mp': [{
                'appid': int(app_id),
                'market_hash_name': market_hash_name,
                'eCurrency': self.currency_id,
                'price_total': int(price_single_item) * int(quantity),
                'quantity': quantity,
                'tradefee_tax': 0,
                'bSaveAddress': True
            }]
        }
        headers = {
            'x-valve-request-type': 'mutationAction'
        }
        url = f'{SteamUrl.COMMUNITY}/market/actions'
        create_order_response = self.session.post(url, headers=headers, json=data)
        if not create_order_response.ok:
                text = 'Problem create buy order. http code: {}'
                raise ApiException(text.format(create_order_response.status_code))
        response = create_order_response.json()['data']
        if response['eResult'] == Result.OK.value:
            return response
        elif response['eResult'] == Result.PENDING.value:
            if not confirm:
                return response
            confirmation_id = response['confirmation_id']
            confirmations = self.confirmations.get_confirmations()
            for confirmation in confirmations:
                if confirmation.creator_id != confirmation_id:
                    continue
                conf_status = self.confirmations.respond_to_confirmation(confirmation)
                if not conf_status:
                    raise ApiException('Confirmation failed')
            print('Order confirmed')
            data['mp'][0]['confirmation_id'] = confirmation_id
            response_after_conf = self.session.post(
                url, headers=headers, json=data).json()['data']
            if response_after_conf['eResult'] == Result.OK.value:
                return response_after_conf
            else:
                raise ApiException(response_after_conf)
        else:
            raise ApiException(response)

    @login_required
    def create_sell_order(self, asset_id: str, app_id: str, context_id: str,
                          money_to_receive: str, amount: int = 1) -> dict:
        data = {
            'assetid': asset_id,
            'sessionid': self.session.cookies.get_dict(domain='steamcommunity.com').get('sessionid'),
            'contextid': context_id,
            'appid': app_id,
            'amount': amount,
            'price': money_to_receive
        }
        referer = f'{SteamUrl.COMMUNITY}/profiles/{self.steam_id}/inventory'
        headers = {'Referer': referer}
        url = SteamUrl.COMMUNITY + '/market/sellitem/'
        response = api_request(self.session, url, headers=headers, data=data)
        if not response['success']:
            raise ApiException(response['message'])
        return response

    @login_required
    def cancel_sell_order(self, sell_listing_id: str) -> None:
        market_action_url = f'{SteamUrl.COMMUNITY}/market/actions'
        data = {
            "m": "CancelSellListing",
            "mp": [str(sell_listing_id)]
        }
        headers = {
            'Referer': f'{SteamUrl.COMMUNITY}/market/activelistings',
            'x-valve-request-type': 'mutationAction'
            }
        cancel_order_response = self.session.post(market_action_url,
            headers=headers, json=data)
        if not cancel_order_response.ok:
            text = 'Problem removing listing. http code: {}'
            raise ApiException(text.format(cancel_order_response.status_code))
        respons_data = cancel_order_response.json()['data']
        if respons_data != 1:
            print(f'Response for cancel {sell_listing_id}: {respons_data}')

    @login_required
    def cancel_buy_order(self, buy_order_id: str) -> dict:
        url = SteamUrl.COMMUNITY + '/market/actions'
        data = {
            "m": "CancelBuyOrder",
            "mp": [str(buy_order_id)]
        }
        headers = {
            'Referer': f'{SteamUrl.COMMUNITY}/market/buyorders',
            'x-valve-request-type': 'mutationAction'
            }
        cancel_order_response = self.session.post(url, headers=headers, json=data)
        if not cancel_order_response.ok:
            text = 'Problem removing buy order. http code: {}'
            raise ApiException(text.format(cancel_order_response.status_code))
        return {'success': cancel_order_response.json()['data']}

    @login_required
    def check_placed_buy_order(self, app_id: str,
                               market_hash_name: str) -> Union[None, dict]:
        url = SteamUrl.COMMUNITY + '/market/listings/{}/{}'
        url_name = urllib.parse.quote(market_hash_name)
        response = self.session.get(url.format(app_id, url_name)).text
        if 'logged_in":true' not in response:
            raise SessionIsInvalid()
        elif 'rgCompactBuyOrders' not in response:
            raise ApiException('No one is selling this item')
        pattern = r'(?<=rgBuyOrders\\":\[)(.*?)(?=\],\\"rgSellOrders)'
        match = re.search(pattern, response)
        if not match or not match.group(0):
            return None
        order = json.loads(match.group(0).encode().decode("unicode_escape"))
        return {
            'order_id': order['buy_orderid'],
            'quantity': int(order['quantity_remaining']),
            'price': order['price']/100,
            'item_name': order['hash_name'],
            'item_link': url.format(app_id, url_name),
            'market_hash_name': order['hash_name']
        }

    def get_my_history(self, events_value: int = 5000, delay: int = 3,
                       attempts: int = 3) -> dict:
        pages = int(events_value/500)
        last_page_value = events_value % 500
        start = 0
        history = []
        while start-pages*500 < 0:
            if attempts > 0:
                try:
                    time.sleep(delay)
                    page = self._get_market_history_page(start)
                    text = 'History page {}/{} received'
                    print(text.format(int(start/500)+1,
                          pages+min(last_page_value, 1)))
                except (TypeError, ApiException) as e:
                    exc_name = type(e). __name__
                    print(f'{exc_name} during receiving the history page')
                    attempts -= 1
                    continue
            else:
                time.sleep(delay)
                page = self._get_market_history_page(start)
                text = 'History page {}/{} received'
                print(text.format(int(start/500)+1,
                      pages+min(last_page_value, 1)))
            start += 500
            for event in page:
                if event not in history:
                    history.append(event)
        else:
            if last_page_value > 0:
                while attempts > 0:
                    try:
                        time.sleep(delay)
                        page = self._get_market_history_page(
                            start, last_page_value)
                        text = 'History page {}/{} received'
                        print(text.format(int(start/500)+1,
                              pages+min(last_page_value, 1)))
                        break
                    except (TypeError, ApiException) as e:
                        exc_name = type(e). __name__
                        print(f'{exc_name} during receiving the history page')
                        attempts -= 1
                        continue
                else:
                    time.sleep(delay)
                    page = self._get_market_history_page(
                            start, last_page_value)
                    text = 'History page {}/{} received'
                    print(text.format(int(start/500)+1,
                          pages+min(last_page_value, 1)))
                for event in page:
                    if event not in history:
                        history.append(event)
        return history

    def get_my_history_up_to_date(self, date: datetime, delay: int = 3,
                                  attempts: int = 3) -> dict:
        history = []
        start = 0
        while True:
            if attempts > 0:
                try:
                    time.sleep(delay)
                    page = self._get_market_history_page(start)
                    print('History page received')
                except (TypeError, ApiException) as e:
                    exc_name = type(e). __name__
                    print(f'{exc_name} during receiving the history page')
                    attempts -= 1
                    continue
            else:
                time.sleep(delay)
                page = self._get_market_history_page(start)
                print('History page received')
            start += 500
            for event in page:
                event_time = datetime.fromtimestamp(event['time_event'])
                if event not in history:
                    if event_time >= date:
                        history.append(event)
                    else:
                        return history
        return history

    def _get_market_history_page(self, start: int = 0,
                                 count: int = 500) -> dict:
        url = SteamUrl.COMMUNITY + '/market/myhistory/render/'
        params = {
            'start': start,
            'count': count,
            'norender': 1
        }
        response = api_request(self.session, url, params)
        if not response['total_count']:
            raise ApiException('An empty response returned')
        return parse_history(response)
