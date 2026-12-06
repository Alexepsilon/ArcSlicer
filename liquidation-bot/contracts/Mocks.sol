// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "./Interfaces.sol";

// Test-only contracts: a tiny fake lending protocol, DEX router and multicall,
// just faithful enough to exercise the liquidator and the bot end to end.

contract MockERC20 {
    string public symbol;
    uint8 public decimals;
    mapping(address => uint256) public balanceOf;
    mapping(address => mapping(address => uint256)) public allowance;

    constructor(string memory s, uint8 d) {
        symbol = s;
        decimals = d;
    }

    function mint(address to, uint256 amount) external {
        balanceOf[to] += amount;
    }

    function approve(address spender, uint256 amount) external returns (bool) {
        allowance[msg.sender][spender] = amount;
        return true;
    }

    function transfer(address to, uint256 amount) external returns (bool) {
        balanceOf[msg.sender] -= amount;
        balanceOf[to] += amount;
        return true;
    }

    function transferFrom(address from, address to, uint256 amount) external returns (bool) {
        allowance[from][msg.sender] -= amount;
        balanceOf[from] -= amount;
        balanceOf[to] += amount;
        return true;
    }
}

interface IFlashReceiver {
    function executeOperation(address asset, uint256 amount, uint256 premium, address initiator, bytes calldata data)
        external
        returns (bool);
}

/// Pool + addresses provider + data provider + oracle in one contract.
/// Each user has at most one collateral asset and one debt asset.
contract MockProtocol {
    event Borrow(
        address indexed reserve,
        address user,
        address indexed onBehalfOf,
        uint256 amount,
        uint8 interestRateMode,
        uint256 borrowRate,
        uint16 indexed referralCode
    );
    event LiquidationCall(
        address indexed collateralAsset,
        address indexed debtAsset,
        address indexed user,
        uint256 debtToCover,
        uint256 liquidatedCollateralAmount,
        address liquidator,
        bool receiveAToken
    );

    struct Position {
        address collateral;
        address debt;
        uint256 collateralAmount;
        uint256 debtAmount;
    }

    uint256 public constant BASE_CURRENCY_UNIT = 1e8;
    uint256 public constant LIQ_THRESHOLD = 8000;
    uint256 public constant LIQ_BONUS = 10500;
    uint256 public constant FLASH_PREMIUM_BPS = 5;

    address[] internal _reserves;
    mapping(address => uint256) public getAssetPrice;
    mapping(address => Position) public positions;

    function getPool() external view returns (address) {
        return address(this);
    }

    function getPriceOracle() external view returns (address) {
        return address(this);
    }

    function getPoolDataProvider() external view returns (address) {
        return address(this);
    }

    function addReserve(address asset, uint256 price) external {
        _reserves.push(asset);
        getAssetPrice[asset] = price;
    }

    function setPrice(address asset, uint256 price) external {
        getAssetPrice[asset] = price;
    }

    function setPosition(address user, address collateral, address debt, uint256 collAmount, uint256 debtAmount)
        external
    {
        positions[user] = Position(collateral, debt, collAmount, debtAmount);
        emit Borrow(debt, user, user, debtAmount, 2, 0, 0);
    }

    function getReservesList() external view returns (address[] memory) {
        return _reserves;
    }

    function _id(address asset) internal view returns (uint256) {
        for (uint256 i = 0; i < _reserves.length; i++) {
            if (_reserves[i] == asset) return i;
        }
        revert("UNKNOWN_RESERVE");
    }

    /// Aave v3 layout: the reserve id is the 8th word.
    function getReserveData(address asset) external view returns (uint256[15] memory out) {
        out[7] = _id(asset);
    }

    /// Aave v3 bitmap: bit 2*id = borrowing, bit 2*id+1 = used as collateral.
    function getUserConfiguration(address user) external view returns (uint256 bits) {
        Position memory p = positions[user];
        if (p.debt != address(0) && p.debtAmount > 0) bits |= 1 << (2 * _id(p.debt));
        if (p.collateral != address(0) && p.collateralAmount > 0) bits |= 1 << (2 * _id(p.collateral) + 1);
    }

    function getAssetsPrices(address[] calldata assets) external view returns (uint256[] memory out) {
        out = new uint256[](assets.length);
        for (uint256 i = 0; i < assets.length; i++) out[i] = getAssetPrice[assets[i]];
    }

    function _value(address asset, uint256 amount) internal view returns (uint256) {
        if (asset == address(0)) return 0;
        return (amount * getAssetPrice[asset]) / (10 ** MockERC20(asset).decimals());
    }

    function getUserAccountData(address user)
        public
        view
        returns (uint256 coll, uint256 debt, uint256, uint256, uint256, uint256 hf)
    {
        Position memory p = positions[user];
        coll = _value(p.collateral, p.collateralAmount);
        debt = _value(p.debt, p.debtAmount);
        hf = debt == 0 ? type(uint256).max : (coll * LIQ_THRESHOLD * 1e18) / (debt * 10000);
        return (coll, debt, 0, LIQ_THRESHOLD, 7500, hf);
    }

    function getUserReserveData(address asset, address user)
        external
        view
        returns (uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint40, bool)
    {
        Position memory p = positions[user];
        uint256 aBal = asset == p.collateral ? p.collateralAmount : 0;
        uint256 vDebt = asset == p.debt ? p.debtAmount : 0;
        return (aBal, 0, vDebt, 0, 0, 0, 0, 0, aBal > 0);
    }

    function getReserveConfigurationData(address asset)
        external
        view
        returns (uint256, uint256, uint256, uint256, uint256, bool, bool, bool, bool, bool)
    {
        return (MockERC20(asset).decimals(), 7500, LIQ_THRESHOLD, LIQ_BONUS, 1000, true, true, false, true, false);
    }

    function flashLoanSimple(address receiver, address asset, uint256 amount, bytes calldata params, uint16)
        external
    {
        uint256 premium = (amount * FLASH_PREMIUM_BPS) / 10000;
        MockERC20(asset).transfer(receiver, amount);
        require(IFlashReceiver(receiver).executeOperation(asset, amount, premium, msg.sender, params), "callback");
        MockERC20(asset).transferFrom(receiver, address(this), amount + premium);
    }

    function liquidationCall(address collateral, address debt, address user, uint256 debtToCover, bool) external {
        Position storage p = positions[user];
        (,,,,, uint256 hf) = getUserAccountData(user);
        require(hf < 1e18, "HEALTHY");
        require(collateral == p.collateral && debt == p.debt, "ASSETS");

        uint256 maxCover = hf > 0.95e18 ? p.debtAmount / 2 : p.debtAmount;
        uint256 cover = debtToCover > maxCover ? maxCover : debtToCover;
        uint256 seized = (_value(debt, cover) * LIQ_BONUS * (10 ** MockERC20(collateral).decimals()))
            / (getAssetPrice[collateral] * 10000);
        if (seized > p.collateralAmount) {
            seized = p.collateralAmount;
            cover = (_value(collateral, seized) * 10000 * (10 ** MockERC20(debt).decimals()))
                / (getAssetPrice[debt] * LIQ_BONUS);
        }

        p.debtAmount -= cover;
        p.collateralAmount -= seized;
        MockERC20(debt).transferFrom(msg.sender, address(this), cover);
        MockERC20(collateral).mint(msg.sender, seized);
        emit LiquidationCall(collateral, debt, user, cover, seized, msg.sender, false);
    }
}

/// Swaps at the oracle price minus a configurable slippage. Speaks all three router dialects.
contract MockRouter {
    MockProtocol public oracle;
    uint256 public slippageBps;

    constructor(MockProtocol o) {
        oracle = o;
    }

    function setSlippage(uint256 bps) external {
        slippageBps = bps;
    }

    function _swap(address tokenIn, address tokenOut, uint256 amountIn, address to) internal returns (uint256 out) {
        MockERC20(tokenIn).transferFrom(msg.sender, address(this), amountIn);
        uint256 value = (amountIn * oracle.getAssetPrice(tokenIn)) / (10 ** MockERC20(tokenIn).decimals());
        out = (value * (10 ** MockERC20(tokenOut).decimals())) / oracle.getAssetPrice(tokenOut);
        out = (out * (10000 - slippageBps)) / 10000;
        MockERC20(tokenOut).mint(to, out);
    }

    function _ends(bytes memory path) internal pure returns (address tokenIn, address tokenOut) {
        uint256 len = path.length;
        assembly {
            tokenIn := shr(96, mload(add(path, 32)))
            tokenOut := shr(96, mload(add(add(path, 32), sub(len, 20))))
        }
    }

    function swapExactTokensForTokens(uint256 amountIn, uint256, address[] calldata path, address to, uint256)
        external
        returns (uint256[] memory amounts)
    {
        amounts = new uint256[](2);
        amounts[0] = amountIn;
        amounts[1] = _swap(path[0], path[path.length - 1], amountIn, to);
    }

    function exactInput(IV3Router.ExactInputParams calldata p) external payable returns (uint256) {
        (address a, address b) = _ends(p.path);
        return _swap(a, b, p.amountIn, p.recipient);
    }

    function exactInput(IV3Router02.ExactInputParams calldata p) external payable returns (uint256) {
        (address a, address b) = _ends(p.path);
        return _swap(a, b, p.amountIn, p.recipient);
    }
}

contract MockMulticall3 {
    function getBlockNumber() external view returns (uint256) {
        return block.number;
    }

    function aggregate3(IMulticall3.Call3[] calldata calls)
        external
        payable
        returns (IMulticall3.Result[] memory results)
    {
        results = new IMulticall3.Result[](calls.length);
        for (uint256 i = 0; i < calls.length; i++) {
            (bool ok, bytes memory ret) = calls[i].target.call(calls[i].callData);
            require(ok || calls[i].allowFailure, "multicall");
            results[i] = IMulticall3.Result(ok, ret);
        }
    }
}

interface IBalancerRecipient {
    function receiveFlashLoan(address[] calldata tokens, uint256[] calldata amounts, uint256[] calldata fees, bytes calldata data)
        external;
}

/// Balancer-style vault: lends what it holds at 0% fee and checks it got everything back.
contract MockBalancerVault {
    function flashLoan(address recipient, address[] calldata tokens, uint256[] calldata amounts, bytes calldata data)
        external
    {
        uint256 before = MockERC20(tokens[0]).balanceOf(address(this));
        MockERC20(tokens[0]).transfer(recipient, amounts[0]);
        uint256[] memory fees = new uint256[](1);
        IBalancerRecipient(recipient).receiveFlashLoan(tokens, amounts, fees, data);
        require(MockERC20(tokens[0]).balanceOf(address(this)) >= before, "BAL#515");
    }
}

/// A tiny Compound v3 market. Prices come from the MockProtocol oracle; each asset's price feed is
/// the asset's own address. Same formulas as Comet for health, absorb and the collateral discount.
contract MockComet {
    event Withdraw(address indexed src, address indexed to, uint256 amount);
    event AbsorbDebt(address indexed absorber, address indexed borrower, uint256 basePaidOut, uint256 usdValue);
    event BuyCollateral(address indexed buyer, address indexed asset, uint256 baseAmount, uint256 collateralAmount);

    MockProtocol public oracle;
    address public baseToken;
    uint256 public baseScale;
    uint256 public storeFrontPriceFactor = 0.6e18;
    uint256 public targetReserves;
    int256 public reserves;
    IComet.AssetInfo[] internal assets;
    mapping(address => uint256) public borrowBalanceOf;
    mapping(address => mapping(address => uint256)) internal collateral;
    mapping(address => uint256) public getCollateralReserves;
    address[] internal accounts;

    constructor(MockProtocol o, address base, uint256 target) {
        oracle = o;
        baseToken = base;
        baseScale = 10 ** MockERC20(base).decimals();
        targetReserves = target;
    }

    function baseTokenPriceFeed() external view returns (address) {
        return baseToken;
    }

    function addAsset(address asset, uint64 liquidateCF, uint64 liquidationFactor) external {
        uint64 scale = uint64(10 ** MockERC20(asset).decimals());
        assets.push(IComet.AssetInfo(uint8(assets.length), asset, asset, scale, liquidateCF, liquidateCF, liquidationFactor, 0));
    }

    function setReserves(int256 r) external {
        reserves = r;
    }

    function numAssets() external view returns (uint8) {
        return uint8(assets.length);
    }

    function getAssetInfo(uint8 i) external view returns (IComet.AssetInfo memory) {
        return assets[i];
    }

    function getPrice(address feed) public view returns (uint256) {
        return oracle.getAssetPrice(feed);
    }

    function getReserves() external view returns (int256) {
        return reserves;
    }

    /// Opens a position: the collateral tokens are minted to the market, the debt is "borrowed".
    function setPosition(address account, address asset, uint256 amount, uint256 debt) external {
        collateral[account][asset] = amount;
        MockERC20(asset).mint(address(this), amount);
        borrowBalanceOf[account] = debt;
        emit Withdraw(account, account, debt);
    }

    function userCollateral(address account, address asset) external view returns (uint128, uint128) {
        return (uint128(collateral[account][asset]), 0);
    }

    function isLiquidatable(address account) public view returns (bool) {
        uint256 debt = borrowBalanceOf[account];
        if (debt == 0) return false;
        uint256 liquidity;
        for (uint256 i; i < assets.length; i++) {
            IComet.AssetInfo memory a = assets[i];
            uint256 value = collateral[account][a.asset] * getPrice(a.priceFeed) / a.scale;
            liquidity += value * a.liquidateCollateralFactor / 1e18;
        }
        return liquidity < debt * getPrice(baseToken) / baseScale;
    }

    function absorb(address absorber, address[] calldata list) external {
        for (uint256 j; j < list.length; j++) {
            address account = list[j];
            require(isLiquidatable(account), "NotLiquidatable");
            for (uint256 i; i < assets.length; i++) {
                address asset = assets[i].asset;
                getCollateralReserves[asset] += collateral[account][asset];
                collateral[account][asset] = 0;
            }
            uint256 debt = borrowBalanceOf[account];
            reserves -= int256(debt);
            borrowBalanceOf[account] = 0;
            emit AbsorbDebt(absorber, account, debt, 0);
        }
    }

    function quoteCollateral(address asset, uint256 baseAmount) public view returns (uint256) {
        IComet.AssetInfo memory a;
        for (uint256 i; i < assets.length; i++) if (assets[i].asset == asset) a = assets[i];
        uint256 discount = storeFrontPriceFactor * (1e18 - a.liquidationFactor) / 1e18;
        uint256 priceDiscounted = getPrice(asset) * (1e18 - discount) / 1e18;
        return getPrice(baseToken) * baseAmount * a.scale / priceDiscounted / baseScale;
    }

    function buyCollateral(address asset, uint256 minAmount, uint256 baseAmount, address recipient) external {
        require(reserves < 0 || uint256(reserves) < targetReserves, "NotForSale");
        uint256 amount = quoteCollateral(asset, baseAmount);
        require(amount >= minAmount, "TooMuchSlippage");
        require(amount <= getCollateralReserves[asset], "InsufficientReserves");
        MockERC20(baseToken).transferFrom(msg.sender, address(this), baseAmount);
        reserves += int256(baseAmount);
        getCollateralReserves[asset] -= amount;
        MockERC20(asset).transfer(recipient, amount);
        emit BuyCollateral(msg.sender, asset, baseAmount, amount);
    }
}
